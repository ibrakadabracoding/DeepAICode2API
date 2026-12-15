#!/usr/bin/env python3
"""出口池自愈（systemd timer 每 30 分钟）：清理死出口、补进新出口。

判定与替换的口径（都是踩坑换来的）：

- curl 直筛 != 网关实拿：共享住宅隧道每次新连接的出口 IP 都可能不同，所以
  「出口是否可用」只能走网关自己的路径验（admin checkin 单号）。
- 死出口要两个号都失败、且错误属于出口类（not_available / 超时 / 无响应）。
  失败是「直连撞 DNS 污染」（dial tcp 31.13/108.160/173.252...）时先等一轮再探，
  因为那是出口探测没通过时的兜底直连，不一定是出口坏。
- 替换顺序：先 rotate-exit（免费、不动池文件）→ 再新建候选（上限 CREATE_TRIES）
  → 都不成，就把这些号挪到现有最闲出口，死出口留到下轮，不影响服务。
- 改的是 /etc/deepaicode2api.pool.txt（mtime 热重载），不重启、不中断在途请求。
"""

import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

ENV = "/etc/deepaicode2api.env"
POOLFILE = "/etc/deepaicode2api.pool.txt"
LOCKFILE = "/root/.pool_heal.lock"
URKEY = "/root/.urkey"
SK = "/root/.sk"
SKM = "/root/.skm"
API = "https://api.bringyour.com"
GW = "http://127.0.0.1:10087"
LANE = "9"
POOL_TARGET = int(os.environ.get("POOL_TARGET", "3"))  # 目标出口条数（不够就增补）
MAX_REPLACE = 2     # 每轮最多处理两条死出口（控住运行时长）
ROTATE_TRIES = 3    # 每条死出口的 rotate-exit 次数
CREATE_TRIES = 20   # 每条死出口最多建几次新候选
LOCK_STALE = 1500   # 锁超过这个秒数视为上次被杀留下的
COUNTRIES = [
    # 2026-12-15 本机实测（免费 URnetwork，1 client）：co 最常落到 Telmex Colombia
    # （住宅 ISP，/theos 200）；cl/tw 连续多次全是机房 ASN（Lumina/LSHIY）。
    # co 放最前并重复，其余国家作兜底。
    "co", "co", "co", "cl", "tw", "mx", "dz", "co", "cl", "tw", "mx", "co", "ph", "vn",
    "th", "id", "in", "pk", "ng", "ke", "eg", "ma", "tn", "bg", "rs", "si", "sk", "pl",
    "hu", "lt", "lv", "ee", "fi", "se", "no", "dk", "nl", "pt", "gr", "il", "ae", "sa",
    "tr", "ua", "kz", "jp", "kr", "sg", "my", "au", "nz", "us", "ca", "gb", "de", "fr",
    "es", "it", "ch",
]
FOREIGN_PREFIXES = ("glados",)  # 别的任务（GLaDOS 签到出口）的 client，不归本池管，任何清理路径都不许删


def foreign(desc):
    return (desc or "").strip().lower().startswith(FOREIGN_PREFIXES)


EXIT_ERRORS = (
    "not_available", "no-body", "timeout", "timed out", "connection reset",
    "context deadline", "dial tcp", "parse-fail", "EOF",
)
FALLBACK_ERRORS = ("dial tcp", "timed out", "timeout", "context deadline")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def sh(args, timeout):
    """跑一条命令并只取 stdout；超时/异常都当空结果（调用方各自兜底）。"""
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def envval(key):
    for line in read_text(ENV).splitlines():
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip()
    return ""


def ekey(u):
    """出口比较键：账号里存 host:port（无 scheme），池文件里有 https://。"""
    u = (u or "").strip().lower()
    return re.sub(r"^[a-z][a-z0-9+.-]*://", "", u).rstrip("/")


def admin(path, body):
    return sh(
        [
            "curl", "-sS", "-m", "240", "-X", "POST",
            "-H", "X-Admin-Password: " + envval("DEEPAI2API_ADMIN_PASSWORD"),
            "-H", "Content-Type: application/json",
            "-d", json.dumps(body),
            GW + path,
        ],
        250,
    )


def accounts():
    raw = sh(
        [
            "curl", "-sS", "-m", "30",
            "-H", "X-Admin-Password: " + envval("DEEPAI2API_ADMIN_PASSWORD"),
            GW + "/admin/api/accounts",
        ],
        40,
    )
    try:
        return json.loads(raw)["items"]
    except (ValueError, KeyError, TypeError):
        return []


def probe_account(aid):
    """通过网关实际路径探这个号（会用到它绑的出口）。"""
    try:
        res = json.loads(admin("/admin/api/checkin", {"id": aid})).get("results") or [{}]
    except ValueError:
        return False, "probe-crashed"
    return bool(res[0].get("ok")), (res[0].get("err") or "")[:120]


def ur_api(path, body=None, method="POST"):
    args = ["curl", "-sS", "-m", "60", "-X", method, "-H", "Authorization: Bearer " + read_text(URKEY).strip()]
    if body is not None:
        args += ["-H", "Content-Type: application/json", "-d", json.dumps(body)]
    try:
        return json.loads(sh(args + [API + path], 70))
    except ValueError:
        return {}


def ur_clients():
    out = []
    for c in ur_api("/network/proxies", None, "GET").get("clients") or []:
        u = (c.get("proxy_client") or {}).get("https_proxy_url") or ""
        if u:
            out.append((c["client_id"], (c.get("device_name") or "?")[:26], u))
    return out


def curl_ok(url):
    """快速预筛（车道 9 两次 200）。只是预筛，最终以网关为准。"""
    for _ in range(2):
        raw = sh(
            [
                "curl", "-sS", "--connect-timeout", "8", "-m", "30", "-x", url,
                "-H", "Api-Key: " + read_text(SK).strip(),
                "-H", "X-DeepAI-Code-Machine: " + read_text(SKM).strip(),
                "-H", "X-DeepAI-Code-Theos: " + LANE,
                "https://api.deepai.org/deepai_code/theos",
            ],
            40,
        )
        try:
            if (json.loads(raw).get("error") or {}).get("code"):
                return False
        except ValueError:
            return False
        time.sleep(3)
    return True


def read_pool():
    if os.path.exists(POOLFILE):
        return [ln.strip() for ln in read_text(POOLFILE).splitlines() if ln.strip()]
    return [u for u in (envval("PROXY_POOL") or "").split(",") if u.strip()]


def write_pool(urls):
    """原子写池文件；写不了只记日志（下一轮再试，不中断本轮）。"""
    tmp = POOLFILE + ".tmp"
    try:
        # 保留原文件的属主/权限：本脚本以 root 运行，而网关可能以非 root（如 ubuntu）
        # 运行；固定 chmod 0600 会让网关下次 mtime 热重载时读不到池文件（2026-12-15 实测）。
        mode, owner = 0o644, None
        try:
            st = os.stat(POOLFILE)
            mode, owner = st.st_mode & 0o777, (st.st_uid, st.st_gid)
        except OSError:
            pass
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(urls) + "\n")
        os.chmod(tmp, mode)
        if owner is not None:
            try:
                os.chown(tmp, owner[0], owner[1])
            except OSError:
                pass
        os.replace(tmp, POOLFILE)
        return True
    except OSError as e:
        log("  写池文件失败", e)
        return False


def exit_ip(url):
    """取这条隧道的出口 IP（失败返回空串）：多国新建常落到同一个住宅对端，
    这种「新 client 同一个 IP」不算增补，池子里多一条只会骗过 POOL_TARGET。"""
    return sh(["curl", "-sS", "-m", "25", "-x", url, "https://api.ipify.org"], 30).strip()


def create_exit(avoid=None):
    """新建一条共享隧道并预筛；返回 (url, client_id) 或 None。
    avoid 里是池子已在用的出口 IP（空串表示这次取不到，不参与比较）。"""
    for i in range(CREATE_TRIES):
        # 免费 URnetwork 计划只有 1 个 active proxy，每次新建落到的出口 IP 在
        # 「同国不同对端」之间抽奖；COUNTRIES 已把命中率最高的 co 排在前面。
        cc = COUNTRIES[i % len(COUNTRIES)]
        r = ur_api(
            "/network/auth-client",
            {
                "description": f"deepai-heal-{cc}-{int(time.time() * 1000) % 1000000}",
                "device_spec": "resident proxy",
                "proxy_config": {"initial_device_state": {"country_code": cc}},
            },
        )
        url = (r.get("proxy_config_result") or {}).get("https_proxy_url") or ""
        if not url:
            if "limit" in json.dumps(r.get("error") or {}):
                log("    建不了：client 上限")
                return None
            continue
        if curl_ok(url):
            ip = exit_ip(url)
            # 取不到出口 IP 就判废：这种隧道一会儿挂一会儿通，进池只会让网关误以为增补成功
            # （实测 2026-12-09：一条 cl 候选 probe_settled 过了，随后整条隧道 curl 超时、网关判 not_available）。
            if not ip:
                log("    候选取不到出口 IP")
            elif avoid and ip in avoid:
                log("    候选与池内出口同 IP", ip)
            else:
                return url, r["client_id"]
        ur_api("/network/remove-clients", {"client_ids": [r["client_id"]]})
        time.sleep(1)
    return None


def probe_settled(aid, tries=4, wait=12):
    """探一个刚绑上的出口：网关对专属出口有后台预检，预检落缓存前会退直连
    （本机直连撞 DNS 污染 → dial tcp 超时），所以第一次失败不能当结论。"""
    err = ""
    for i in range(tries):
        ok, err = probe_account(aid)
        if ok:
            return True, ""
        if i + 1 < tries:
            time.sleep(wait)
    return False, err


def try_replace(url, ids):
    """处理一条有主死出口；返回 True 表示已换新/复活。"""
    urls_by_exit = [c for c in ur_clients() if ekey(c[2]) == ekey(url)]
    # 第一招：rotate-exit（URL 不变，出口 IP 换一个）
    if urls_by_exit:
        for i in range(ROTATE_TRIES):
            ur_api("/network/proxy/rotate-exit", {"client_id": urls_by_exit[0][0]})
            time.sleep(5)
            ok, err = probe_account(ids[0])
            if ok:
                log("    rotate 后复活", url.split(".")[0][-8:])
                return True
            log("    rotate", i + 1, err[:50])
    # 第二招：新建候选，走网关复验（避开池里其它出口已用的 IP）
    avoid = {exit_ip(u) for u in read_pool() if ekey(u) != ekey(url)} - {""}
    cand = create_exit(avoid)
    if not cand:
        # 免费 URnetwork 计划只允许 1 个 active proxy：死出口自己占着唯一的槽位，
        # 不先删它就永远「建不了：client 上限」，自愈会静默失效（2026-12-15 实测）。
        dead_clients = [c[0] for c in ur_clients() if ekey(c[2]) == ekey(url) and not foreign(c[1])]
        if dead_clients:
            log("    释放死出口的 client 槽位", len(dead_clients))
            ur_api("/network/remove-clients", {"client_ids": dead_clients})
            time.sleep(2)
            cand = create_exit(avoid)
    if cand:
        new_url, cid = cand
        pool = read_pool()
        if new_url not in pool:
            write_pool(pool + [new_url])
        admin("/admin/api/accounts", {"action": "assign-proxy", "id": ids[0], "reassign": True})
        ok, err = probe_settled(ids[0])
        if ok:
            kept = [u for u in read_pool() if ekey(u) != ekey(url)]
            if new_url not in kept:
                kept.append(new_url)
            write_pool(kept)
            for aid in ids[1:]:
                admin("/admin/api/accounts", {"action": "assign-proxy", "id": aid, "reassign": True})
            dead_clients = [c[0] for c in ur_clients() if ekey(c[2]) == ekey(url) and not foreign(c[1])]
            if dead_clients:
                ur_api("/network/remove-clients", {"client_ids": dead_clients})
            log("    换新出口", new_url.split(".")[0][-8:], "→ 迁移", len(ids), "个号")
            return True
        log("    候选未过网关", new_url.split(".")[0][-8:], err[:50])
        write_pool([u for u in read_pool() if u != new_url])
        ur_api("/network/remove-clients", {"client_ids": [cid]})
    # 第三招：把号挪到现有最闲出口（先从池里摘掉，避免又被选中）
    write_pool([u for u in read_pool() if ekey(u) != ekey(url)])
    for aid in ids:
        admin("/admin/api/accounts", {"action": "assign-proxy", "id": aid, "reassign": True})
    if ekey(url) not in [ekey(u) for u in read_pool()]:
        write_pool(read_pool() + [url])
    log("    挪号到现有出口", len(ids), "个（死出口留池等下轮）")
    return False


TOPUP_MARK = "/root/.pool_topup_fail"
TOPUP_COOLDOWN = 3 * 3600  # 增补失败后的冷却：新建出口目前整批被上游判 not_available，
                          # 没冷却的话每轮 30 分钟都要建/删 20 条 client


def mark_topup_fail():
    """记下增补失败时间；写不了只影响冷却，不影响本轮结果。"""
    try:
        with open(TOPUP_MARK, "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
    except OSError as e:
        log("  写增补标记失败", e)


def topup_cooling():
    try:
        return time.time() - os.path.getmtime(TOPUP_MARK) < TOPUP_COOLDOWN
    except OSError:
        return False


def topup(by_exit):
    """池子少于 POOL_TARGET 时增补一条，并用真实账号走网关验。"""
    pool = read_pool()
    if len(pool) >= POOL_TARGET:
        return
    if topup_cooling():
        log("  增补冷却中（上次新建全部被上游拒）")
        return
    cand = create_exit({exit_ip(u) for u in pool} - {""})
    if not cand:
        log("  增补失败（新建耗尽）")
        mark_topup_fail()
        return
    new_url, cid = cand
    counts = {k: len(v) for k, v in by_exit.items() if v}
    donor = (by_exit.get(max(counts, key=lambda k: counts[k])) or [None])[-1] if counts else None
    write_pool(pool + [new_url])
    if donor is None:
        log("  增补了出口但没有号可验")
        return
    admin("/admin/api/accounts", {"action": "assign-proxy", "id": donor, "reassign": True})
    ok, err = probe_settled(donor)
    if ok:
        log("  增补成功", new_url.split(".")[0][-8:])
        return
    log("  增补未过网关", new_url.split(".")[0][-8:], err[:50])
    write_pool([u for u in read_pool() if u != new_url])
    admin("/admin/api/accounts", {"action": "assign-proxy", "id": donor, "reassign": True})
    ur_api("/network/remove-clients", {"client_ids": [cid]})
    # 刚才那次探测把号打成了 degraded，回滚后再签一次把它洗回来。
    probe_account(donor)
    mark_topup_fail()


def create_lock():
    try:
        fd = os.open(LOCKFILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        return True
    except FileExistsError:
        try:
            age = time.time() - os.path.getmtime(LOCKFILE)
        except OSError:
            return False
        if age <= LOCK_STALE:
            return False
        try:
            os.replace(LOCKFILE, LOCKFILE + ".stale")
        except OSError as e:
            log("清理陈旧锁失败", e)
            return False
        return create_lock()
    except OSError as e:
        log("创建锁失败", e)
        return False


def drop_lock():
    try:
        os.unlink(LOCKFILE)
    except OSError as e:
        log("删锁失败（下轮会按陈旧锁处理）", e)


def prune_orphans(pool):
    """UR 账号侧只留池子里的出口（计划上限是按 active proxy 算的，留垃圾会挡住增补）。
    例外：description 命中 FOREIGN_PREFIXES 的 client 属于其它消费方，不删。"""
    if not pool:
        return
    keep = {ekey(u) for u in pool}
    orphans = [c[0] for c in ur_clients() if ekey(c[2]) not in keep and not foreign(c[1])]
    if orphans:
        ur_api("/network/remove-clients", {"client_ids": orphans})
        log("  清掉池外 UR client", len(orphans))


def is_vpn_error(msg):
    """上游按出口判 VPN 时的文案（没有错误码，只能认字符串）。"""
    return "not available with a VPN" in msg


def vpn_to_replace(vpn, alive, pool_size):
    """决定 VPN 被拒的出口要不要替换。

    全池同时被判 VPN 多半是账号级封禁，rotate / 换出口都是白花时间；只有至少
    一条别的出口活着（或池子里就这一条，不换就彻底没服务）才当死出口处理。
    """
    if vpn and (alive or pool_size == 1):
        return list(vpn)
    return []


def find_dead(pool, by_exit):
    dead, vpn, alive = [], [], 0
    for url in pool:
        ids = by_exit.get(ekey(url), [])[:2]
        if not ids:
            if not curl_ok(url):
                dead.append(url)
            continue
        with ThreadPoolExecutor(max_workers=2) as ex:
            res = list(ex.map(probe_account, ids))
        fails = [e for ok, e in res if not ok]
        if not fails:
            log("  活", url.split(".")[0][-8:])
            alive += 1
            continue
                # VPN 拒结是出口级的（2026-12-10 实测：同一条出口上两个号都回这句，
        # 别的出口上的号 200）；但它拿不到错误码，只能按文案认。
        if all(is_vpn_error(e) for e in fails):
            vpn.append(url)
            log("  VPN 被拒（待定）", url.split(".")[0][-8:])
            continue
        if not all(any(k in e for k in EXIT_ERRORS) for e in fails):
            log("  可疑（非出口错误，不动）", url.split(".")[0][-8:], fails[0][:60])
            continue
        if all(any(k in e for k in FALLBACK_ERRORS) for e in fails):
            log("  直连兜底失败，等 20s 复探", url.split(".")[0][-8:])
            time.sleep(20)
            with ThreadPoolExecutor(max_workers=2) as ex:
                res = list(ex.map(probe_account, ids))
            if all(ok for ok, _ in res):
                log("  复探通过", url.split(".")[0][-8:])
                alive += 1
                continue
        dead.append(url)
        log("  死", url.split(".")[0][-8:], fails[0][:70])
    # 全池同时被判 VPN 多半是账号级封禁，此时 rotate / 换出口都是白花时间，
    # 所以只有至少一条别的出口活着（或池子里就这一条，不换就彻底没服务）时，
    # 才把 VPN 被拒的出口当死出口替换。
    if vpn and not vpn_to_replace(vpn, alive, len(pool)):
        for url in vpn:
            log("  全池都被判 VPN，本轮不动", url.split(".")[0][-8:])
    for url in vpn_to_replace(vpn, alive, len(pool)):
        log("  VPN 被拒→按死出口替换", url.split(".")[0][-8:])
        dead.append(url)
    return dead


def selfcheck():
    """纯逻辑自检（不联网）：CI 每次跑，防的是「改出口策略时静默写错一条分支」。"""
    a, b = "http://u:p@host-a:7119", "http://u:p@host-b:7119"
    assert ekey(a) == ekey(a)
    assert ekey(a) != ekey(b)
    # 同一个出口的不同 scheme / 大小写必须归一（同 IP 被当新出口是 12-09 的真 bug）
    assert ekey("HTTPS://u:p@Host-A:7119") == ekey(a), ekey("HTTPS://u:p@Host-A:7119")

    msg = "DeepAI is not available with a VPN"  # 线上原句：带空格、无错误码
    assert is_vpn_error(msg)
    assert not is_vpn_error("auth_required")
    assert not is_vpn_error("not_available")

    assert vpn_to_replace([a], alive=0, pool_size=1) == [a]
    assert vpn_to_replace([a], alive=1, pool_size=3) == [a]
    assert vpn_to_replace([a, b], alive=0, pool_size=2) == []
    assert vpn_to_replace([], alive=2, pool_size=2) == []
    print("pool-heal selfcheck OK")


def main():
    if "--selfcheck" in sys.argv:
        selfcheck()
        return 0
    if not create_lock():
        log("上一轮还在跑，跳过")
        return 0
    try:
        pool, accs = read_pool(), accounts()
        if not pool or not accs:
            log("池/账号读不到", len(pool), len(accs))
            return 0
        by_exit = {}
        for a in accs:
            by_exit.setdefault(ekey(a.get("proxy")), []).append(a["id"])
        log("池", len(pool), "账号", len(accs), "出口", len(by_exit))

        prune_orphans(pool)
        dead = find_dead(pool, by_exit)
        if not dead:
            log("无需替换")
        else:
            if len(pool) - len(dead) < 1:
                log("警告：全部出口都被判死，本轮只处理头两条，人工介入")
            for url in dead[:MAX_REPLACE]:
                ids = by_exit.get(ekey(url)) or []
                log("  处理", url.split(".")[0][-8:], "号", len(ids))
                if not ids:
                    # 无主死出口：直接从池里摘掉并删 UR client
                    write_pool([u for u in read_pool() if ekey(u) != ekey(url)])
                    orphan = [c[0] for c in ur_clients() if ekey(c[2]) == ekey(url) and not foreign(c[1])]
                    if orphan:
                        ur_api("/network/remove-clients", {"client_ids": orphan})
                    log("    已清理无主出口")
                    continue
                try_replace(url, ids)
            log("本轮结束：死", len(dead))
        # 增补必须每轮都跑：只在「有死出口」时补会让池子永久停在不足的状态。
        topup(by_exit)
        return 0
    finally:
        drop_lock()


if __name__ == "__main__":
    sys.exit(main())
