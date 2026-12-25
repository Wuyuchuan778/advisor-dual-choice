# -*- coding: utf-8 -*-
"""双选系统 · 数据层（SQLite）。

设计要点
- 一个 SQLite 文件放在程序目录，老师电脑上跑服务，学生用局域网 IP 访问，共享同一份数据
- 所有写操作走 BEGIN IMMEDIATE 事务，名额校验在事务内完成 → 不会超卖
- 三个阶段：filling（学生填报）→ picking（导师挑选）→ adjusting（调剂）→ closed
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

DB_PATH = Path(__file__).parent / "advisors.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS students(
    sid        TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    type       TEXT NOT NULL DEFAULT 'NM',      -- NM | MBA
    direction  TEXT NOT NULL DEFAULT 'finance', -- finance | insurance
    school     TEXT,      -- 本科院校
    major      TEXT,      -- 本科专业
    gpa        TEXT,
    english    TEXT,      -- 英语成绩
    experience TEXT,      -- 科研 / 实习经历
    award      TEXT,      -- 获奖
    phone      TEXT,
    email      TEXT,
    statement  TEXT,      -- 个人陈述 / 研究意向
    note       TEXT
);
CREATE TABLE IF NOT EXISTS teachers(
    tid         TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT '副教授',
    directions  TEXT NOT NULL DEFAULT 'finance;insurance',
    can_mba     INTEGER NOT NULL DEFAULT 0,
    quota_min   INTEGER NOT NULL DEFAULT 2,
    quota_max   INTEGER NOT NULL DEFAULT 6,
    mba_max     INTEGER NOT NULL DEFAULT 3,
    intro       TEXT,      -- 个人简介
    research    TEXT,      -- 研究方向
    requirement TEXT,      -- 招生要求
    office      TEXT,      -- 办公室
    email       TEXT,
    homepage    TEXT       -- 个人主页
);
CREATE TABLE IF NOT EXISTS choices(
    sid  TEXT NOT NULL,
    tid  TEXT NOT NULL,
    rank INTEGER NOT NULL,
    ts   TEXT NOT NULL,
    PRIMARY KEY(sid, rank),
    UNIQUE(sid, tid)
);
CREATE TABLE IF NOT EXISTS picks(
    sid      TEXT PRIMARY KEY,
    tid      TEXT NOT NULL,
    ts       TEXT NOT NULL,
    by_admin INTEGER NOT NULL DEFAULT 0,
    source   TEXT NOT NULL DEFAULT 'pick'   -- pick | claim | admin
);
CREATE TABLE IF NOT EXISTS config(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS logs(
    ts TEXT NOT NULL, actor TEXT, action TEXT, detail TEXT
);

CREATE TABLE IF NOT EXISTS teacher_confirm(
    tid TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    n INTEGER NOT NULL
);
"""

ASSOCIATE = {"副教授", "教授", "研究员", "副研究员"}


def mba_title_ok(title) -> bool:
    """MBA 导师职称：正教授、副教授、正研究员、副研究员；讲师/助理教授不可。"""
    t = str(title or "").strip()
    if not t or t == "待补充":
        return False
    if "讲师" in t or "助理教授" in t:
        return False
    return ("教授" in t) or ("研究员" in t)


def has_associate_title(title) -> bool:
    """职称是否达到副教授及以上（支持“副教授、博士生导师”这类写法）。"""
    t = str(title or "")
    return any(k in t for k in ASSOCIATE)


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_db() -> None:
    with connect() as con:
        con.executescript(SCHEMA)
        cur = con.execute("SELECT value FROM config WHERE key='phase'").fetchone()
        if not cur:
            con.execute("INSERT INTO config(key,value) VALUES('phase','filling')")
            con.execute("INSERT INTO config(key,value) VALUES('title','导师双选')")


def get_phase() -> str:
    with connect() as con:
        r = con.execute("SELECT value FROM config WHERE key='phase'").fetchone()
        return r["value"] if r else "filling"


def set_phase(phase: str, actor: str = "admin") -> None:
    with connect() as con:
        con.execute("UPDATE config SET value=? WHERE key='phase'", (phase,))
        con.execute("INSERT INTO logs VALUES(?,?,?,?)", (now(), actor, "set_phase", phase))


# ------------------------------------------------------------------ 查询
def norm_type(v) -> str:
    s = str(v).strip()
    return "MBA" if s.upper() == "MBA" else "NM"


def norm_dir(v) -> str:
    s = str(v).strip()
    return "insurance" if ("保险" in s or s.lower().startswith("insur")) else "finance"


def dirs(t: sqlite3.Row) -> set:
    return {d.strip() for d in str(t["directions"]).split(";") if d.strip()}


POOL_LABEL = {"finance": "金融类", "insurance": "保险类", "mba": "金融MBA"}
NM_CAP_PER_TEACHER = 6      # 金融类 / 保险类：每位导师上限 4 人


def pool_for_student(s) -> str:
    """学生属于哪份名单：mba / insurance / finance。"""
    if norm_type(s["type"]) == "MBA":
        return "mba"
    return "insurance" if (s["direction"] == "insurance") else "finance"


def load_pools(con) -> dict:
    """{tid: {pool, ...}}"""
    d = {}
    for r in con.execute("SELECT tid,pool FROM teacher_pool"):
        d.setdefault(r[0], set()).add(r[1])
    return d


def load_counts(con):
    """(每位导师已锁学生总数, 其中 MBA 人数)"""
    tot, mba = {}, {}
    for r in con.execute(
            "SELECT p.tid, COUNT(*) n, "
            "SUM(CASE WHEN s.type='MBA' THEN 1 ELSE 0 END) m "
            "FROM picks p JOIN students s ON s.sid=p.sid GROUP BY p.tid"):
        tot[r["tid"]] = r["n"]
        mba[r["tid"]] = r["m"] or 0
    return tot, mba


def teacher_ok_for(t, s, pools=None, cnt=None, cnt_mba=None) -> bool:
    """该导师是否出现在这名学生的可选名单里。

    · 金融类学生 → 金融类名单内，且已锁定学生 < 4
    · 保险类学生 → 保险类名单内，且已锁定学生 < 4
    · 金融MBA    → 金融MBA 名单内，或目前一个学生都没有的导师；已带 MBA 未超 mba_max
    """
    pool = pool_for_student(s)
    tid = t["tid"]
    if pools is None:
        with connect() as con:
            pools = load_pools(con)
            cnt, cnt_mba = load_counts(con)
    ps = pools.get(tid, set())
    n_all = (cnt or {}).get(tid, 0)
    n_mba = (cnt_mba or {}).get(tid, 0)
    if pool == "mba":
        # 必须专业匹配：MBA 学生只认 MBA 名单
        if "mba" not in ps:
            return False
        # 职称必须是正/副教授或正/副研究员，讲师不可
        if not mba_title_ok(t["title"]):
            return False
        return n_mba < int(t["mba_max"] or 3)
    if pool not in ps:
        return False
    return (n_all - n_mba) < NM_CAP_PER_TEACHER


def login_student(sid: str, name: str):
    with connect() as con:
        r = con.execute("SELECT * FROM students WHERE sid=?", (sid.strip(),)).fetchone()
    if r and r["name"].strip() == name.strip():
        return r
    return None


def login_teacher(tid: str, name: str):
    """只认学校工号（如 20260042）登录。

    少数老师名单里没有工号，这类才允许用系统编号（T96）作为兜底。
    """
    key = (tid or "").strip()
    if not key:
        return None
    with connect() as con:
        r = con.execute("SELECT * FROM teachers WHERE staff_id=?", (key,)).fetchone()
        if not r:
            r = con.execute(
                "SELECT * FROM teachers WHERE tid=? AND (staff_id IS NULL OR staff_id='')",
                (key,)).fetchone()
    if r and r["name"].strip() == name.strip():
        return r
    return None


def teacher_board(for_student: sqlite3.Row | None = None):
    """导师列表 + 报名人数 + 已录取 + 剩余名额。"""
    with connect() as con:
        rows = con.execute("SELECT * FROM teachers ORDER BY tid").fetchall()
        applied = {r["tid"]: r["n"] for r in con.execute(
            "SELECT tid, COUNT(*) n FROM choices GROUP BY tid").fetchall()}
        picked = {r["tid"]: r["n"] for r in con.execute(
            "SELECT tid, COUNT(*) n FROM picks GROUP BY tid").fetchall()}
        ty = {r["tid"]: (r["nm"], r["mba"]) for r in con.execute(
            "SELECT t.tid, "
            "(SELECT COUNT(*) FROM picks p JOIN students s ON s.sid=p.sid "
            " WHERE p.tid=t.tid AND s.type='NM') AS nm, "
            "(SELECT COUNT(*) FROM picks p JOIN students s ON s.sid=p.sid "
            " WHERE p.tid=t.tid AND s.type='MBA') AS mba "
            "FROM teachers t").fetchall()}
        pools = load_pools(con)
        cnt, cnt_mba = load_counts(con)
    out = []
    for t in rows:
        nm_n, mba_n = ty.get(t["tid"], (0, 0))
        if for_student is not None and norm_type(for_student["type"]) == "MBA":
            cap, got = t["mba_max"], mba_n
        else:
            cap, got = t["quota_max"], nm_n
        ps = pools.get(t["tid"], set())
        pool_txt = "/".join(POOL_LABEL[p] for p in ("finance", "insurance", "mba") if p in ps) or "—"
        out.append({
            "tid": t["tid"],
            "工号": (t["staff_id"] or t["tid"]),
            "导师": t["name"], "职称": t["title"],
            "名单": pool_txt,
            "方向": "/".join(sorted(dirs(t))),
            "可带MBA": "是" if t["can_mba"] else "否",
            "普硕上限": t["quota_max"], "MBA上限": t["mba_max"],
            "已带普硕": nm_n, "已带MBA": mba_n,
            "名额上限": cap, "下限": t["quota_min"],
            "已报名": applied.get(t["tid"], 0),
            "已录取": got, "剩余": max(0, cap - got),
            "研究方向": t["research"] or "",
            "招生要求": t["requirement"] or "",
            "简介": t["intro"] or "",
            "办公室": t["office"] or "",
            "邮箱": t["email"] or "",
            "主页": t["homepage"] or "",
            "_eligible": (True if for_student is None
                          else teacher_ok_for(t, for_student, pools, cnt, cnt_mba)),
        })
    return out


def my_choices(sid: str):
    with connect() as con:
        return con.execute(
            "SELECT c.rank, c.tid, t.name, t.title FROM choices c "
            "JOIN teachers t ON t.tid=c.tid WHERE c.sid=? ORDER BY c.rank", (sid,)).fetchall()


def my_pick(sid: str):
    with connect() as con:
        return con.execute(
            "SELECT p.*, t.name, t.title FROM picks p JOIN teachers t ON t.tid=p.tid "
            "WHERE p.sid=?", (sid,)).fetchone()


# ------------------------------------------------------------------ 写操作（并发安全）
def is_locked(sid: str) -> bool:
    """该生是否已被锁档（导入时预分配，不能再改）。"""
    with connect() as con:
        r = con.execute("SELECT source FROM picks WHERE sid=?", (sid,)).fetchone()
    return bool(r and r["source"] == "locked")


def teacher_locked(tid: str):
    """锁档到该导师的学生（已确认，无需再选）。"""
    with connect() as con:
        return con.execute(
            "SELECT s.sid, s.name, s.type, s.direction, s.major, s.statement, p.ts "
            "FROM picks p JOIN students s ON s.sid=p.sid "
            "WHERE p.tid=? AND p.source='locked' ORDER BY s.sid", (tid,)).fetchall()


def lock_student(sid: str, tid: str, ts: str | None = None) -> tuple[bool, str]:
    """把学生锁定到某位导师（导入或管理员操作）。"""
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        s = con.execute("SELECT * FROM students WHERE sid=?", (sid,)).fetchone()
        t = con.execute("SELECT * FROM teachers WHERE tid=?", (tid,)).fetchone()
        if not s or not t:
            con.execute("ROLLBACK")
            return False, "学生或导师不存在"
        con.execute("DELETE FROM picks WHERE sid=?", (sid,))
        con.execute("INSERT INTO picks(sid,tid,ts,by_admin,source) VALUES(?,?,?,1,'locked')",
                    (sid, tid, ts or now()))
        con.execute("DELETE FROM choices WHERE sid=?", (sid,))
        con.execute("COMMIT")
        return True, "%s 已锁定到 %s" % (s["name"], t["name"])
    except Exception as e:                       # noqa: BLE001
        con.execute("ROLLBACK")
        return False, "锁定失败：%s" % e
    finally:
        con.close()


def _type_counts(con):
    """每位导师已录取的普通硕士 / MBA 人数。"""
    rows = con.execute(
        "SELECT t.*, "
        "(SELECT COUNT(*) FROM picks p JOIN students s ON s.sid=p.sid "
        " WHERE p.tid=t.tid AND s.type='NM') AS nm, "
        "(SELECT COUNT(*) FROM picks p JOIN students s ON s.sid=p.sid "
        " WHERE p.tid=t.tid AND s.type='MBA') AS mba "
        "FROM teachers t ORDER BY t.tid").fetchall()
    return rows


MBA_MIN = 0


def teacher_can_take(t, stype: str) -> bool:
    """该导师是否有资格带这类学生（MBA 须副教授及以上）。"""
    if stype == "MBA":
        return bool(t["can_mba"]) and has_associate_title(t["title"])
    return True


def quota_gate(stype: str = "NM"):
    """按学生类别计算名额闸门：先补齐下限，再放开余量。

    stype = "NM"  普通硕士：每位导师 2–6 人
    stype = "MBA" MBA：每位导师 1–3 人，且导师须副教授及以上
    """
    with connect() as con:
        rows = _type_counts(con)
    status = {}
    for t in rows:
        # 普硕看学生总数（不论类别），MBA 只看 MBA 人数
        n = t["nm"] if stype == "NM" else t["mba"]
        if stype == "NM":
            lo, hi = t["quota_min"], t["quota_max"]
        else:
            lo, hi = MBA_MIN, t["mba_max"]
        ok = teacher_can_take(t, stype)
        status[t["tid"]] = {
            "n": n, "min": lo, "max": hi, "eligible": ok,
            "nm": t["nm"], "mba": t["mba"],
            "label": ("无资格" if not ok else
                      ("已满" if n >= hi else
                       ("未达下限（缺 %d）" % (lo - n) if n < lo else
                        "已达下限（余 %d）" % (hi - n)))),
            "open": False,
        }
    needy = [tid for tid, v in status.items() if v["eligible"] and v["n"] < v["min"]]
    stage = "below_min" if needy else "normal"
    for tid, v in status.items():
        if not v["eligible"] or v["n"] >= v["max"]:
            v["open"] = False
        elif v["n"] < v["min"]:
            v["open"] = (stage == "below_min")
        else:
            v["open"] = (stage == "normal")
    return stage, status


def open_teachers(stype: str = "NM") -> list:
    """当前阶段该类别学生可以选的导师工号。"""
    _, status = quota_gate(stype)
    return [tid for tid, v in status.items() if v["open"]]


def save_choices(sid: str, tids: list[str]) -> tuple[bool, str]:
    """学生提交 1–3 个志愿：清空后重写，整个过程在一个事务里。"""
    tids = [t for t in tids if t]
    if not (1 <= len(tids) <= 2):
        return False, "请选择 1–2 个志愿"
    if len(set(tids)) != len(tids):
        return False, "志愿不能重复"
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        s = con.execute("SELECT * FROM students WHERE sid=?", (sid,)).fetchone()
        if not s:
            con.execute("ROLLBACK")
            return False, "学生不存在"
        gate_stage, gate = quota_gate(s["type"])
        phase = con.execute("SELECT value FROM config WHERE key='phase'").fetchone()["value"]
        if phase != "filling":
            con.execute("ROLLBACK")
            return False, "填报阶段已结束"
        locked = con.execute("SELECT source FROM picks WHERE sid=?", (sid,)).fetchone()
        if locked:
            con.execute("ROLLBACK")
            return False, "你的档案已锁定到某位导师，不能更改志愿"
        for tid in tids:
            t = con.execute("SELECT * FROM teachers WHERE tid=?", (tid,)).fetchone()
            if not t:
                con.execute("ROLLBACK")
                return False, "导师 %s 不存在" % tid
            if not teacher_ok_for(t, s):
                con.execute("ROLLBACK")
                return False, "%s 不符合你的方向或职称要求" % t["name"]
            g = gate.get(tid)
            if g and not g["open"]:
                con.execute("ROLLBACK")
                if g["label"] == "已满":
                    return False, "%s 已招满（%d/%d）" % (t["name"], g["n"], g["max"])
                if gate_stage == "below_min" and g["label"].startswith("已达下限"):
                    return False, ("当前仍在补齐下限阶段，只能选还没达到下限的导师；"
                                   "%s 已达下限，暂不开放" % t["name"])
                return False, "当前阶段不能选 %s（%s）" % (t["name"], g["label"])
        con.execute("DELETE FROM choices WHERE sid=?", (sid,))
        for i, tid in enumerate(tids, 1):
            con.execute("INSERT INTO choices(sid,tid,rank,ts) VALUES(?,?,?,?)",
                        (sid, tid, i, now()))
        con.execute("INSERT INTO logs VALUES(?,?,?,?)", (now(), sid, "save_choices", ",".join(tids)))
        con.execute("COMMIT")
        return True, "已保存 %d 个志愿" % len(tids)
    except Exception as e:                       # noqa: BLE001
        con.execute("ROLLBACK")
        return False, "保存失败：%s" % e
    finally:
        con.close()


def teacher_applicants(tid: str):
    """报了我的学生（按志愿序、学号），带完整档案，并标出是否已被其他导师录取。"""
    with connect() as con:
        rows = con.execute(
            "SELECT c.sid, c.rank, c.ts, s.name, s.type, s.direction, "
            "       s.school, s.major, s.gpa, s.english, s.experience, s.award, "
            "       s.phone, s.email, s.statement, "
            "       (SELECT tid FROM picks WHERE picks.sid=c.sid) AS picked_by "
            "FROM choices c JOIN students s ON s.sid=c.sid "
            "WHERE c.tid=? ORDER BY c.rank, c.sid", (tid,)).fetchall()
    return rows


def save_picks(tid: str, sids: list[str]) -> tuple[bool, str]:
    """导师提交录取名单：校验名额、职称、是否在自己申请人里、是否已被别人抢走。"""
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        t = con.execute("SELECT * FROM teachers WHERE tid=?", (tid,)).fetchone()
        if not t:
            con.execute("ROLLBACK")
            return False, "导师不存在"
        phase = con.execute("SELECT value FROM config WHERE key='phase'").fetchone()["value"]
        if phase != "picking":
            con.execute("ROLLBACK")
            return False, "当前不是导师挑选阶段"
        if len(sids) > t["quota_max"]:
            con.execute("ROLLBACK")
            return False, "超出名额上限（最多 %d 人）" % t["quota_max"]
        mba_n = 0
        for sid in sids:
            s = con.execute("SELECT * FROM students WHERE sid=?", (sid,)).fetchone()
            if not s:
                con.execute("ROLLBACK")
                return False, "学生 %s 不存在" % sid
            chosen = con.execute("SELECT 1 FROM choices WHERE sid=? AND tid=?",
                                 (sid, tid)).fetchone()
            if not chosen:
                con.execute("ROLLBACK")
                return False, "%s 没有报你，不能录取" % s["name"]
            if not teacher_ok_for(t, s):
                con.execute("ROLLBACK")
                return False, "%s 不符合方向/职称要求" % s["name"]
            other = con.execute("SELECT tid FROM picks WHERE sid=?", (sid,)).fetchone()
            if other and other["tid"] != tid:
                con.execute("ROLLBACK")
                return False, "%s 已被其他导师录取" % s["name"]
            if norm_type(s["type"]) == "MBA":
                mba_n += 1
        if mba_n > t["mba_max"]:
            con.execute("ROLLBACK")
            return False, "MBA 最多 %d 人，你选了 %d 人" % (t["mba_max"], mba_n)
        con.execute("DELETE FROM picks WHERE tid=?", (tid,))
        for sid in sids:
            con.execute("INSERT INTO picks(sid,tid,ts,by_admin,source) VALUES(?,?,?,0,'pick')", (sid, tid, now()))
        con.execute("INSERT INTO logs VALUES(?,?,?,?)", (now(), tid, "save_picks", ",".join(sids)))
        con.execute("COMMIT")
        return True, "已录取 %d 人" % len(sids)
    except Exception as e:                       # noqa: BLE001
        con.execute("ROLLBACK")
        return False, "保存失败：%s" % e
    finally:
        con.close()


def admin_assign(sid: str, tid: str) -> tuple[bool, str]:
    """管理员手动指派（调剂阶段用）。"""
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        s = con.execute("SELECT * FROM students WHERE sid=?", (sid,)).fetchone()
        t = con.execute("SELECT * FROM teachers WHERE tid=?", (tid,)).fetchone()
        if not s or not t:
            con.execute("ROLLBACK")
            return False, "学生或导师不存在"
        if not teacher_ok_for(t, s):
            con.execute("ROLLBACK")
            return False, "该导师不在你的可选名单里，或名额已满"
        if norm_type(s["type"]) == "MBA":
            n = con.execute(
                "SELECT COUNT(*) n FROM picks p JOIN students ss ON ss.sid=p.sid "
                "WHERE p.tid=? AND ss.type='MBA'", (tid,)).fetchone()["n"]
            if n >= t["mba_max"]:
                con.execute("ROLLBACK")
                return False, "%s 的 MBA 名额已满（%d/%d）" % (t["name"], n, t["mba_max"])
        else:
            n = con.execute(
                "SELECT COUNT(*) n FROM picks p JOIN students ss ON ss.sid=p.sid "
                "WHERE p.tid=? AND ss.type<>'MBA'", (tid,)).fetchone()["n"]
            if n >= t["quota_max"]:
                con.execute("ROLLBACK")
                return False, "%s 普硕名额已满（%d/%d）" % (t["name"], n, t["quota_max"])
        con.execute("INSERT INTO picks(sid,tid,ts,by_admin,source) VALUES(?,?,?,1,'admin') "
                    "ON CONFLICT(sid) DO UPDATE SET tid=excluded.tid, ts=excluded.ts, "
                    "by_admin=1, source='admin'", (sid, tid, now()))
        con.execute("INSERT INTO logs VALUES(?,?,?,?)", (now(), "admin", "assign", "%s->%s" % (sid, tid)))
        con.execute("COMMIT")
        return True, "已指派 %s 给 %s" % (s["name"], t["name"])
    except Exception as e:                       # noqa: BLE001
        con.execute("ROLLBACK")
        return False, "失败：%s" % e
    finally:
        con.close()


def teacher_list_count_in(con, tid: str) -> int:
    """该导师页面上的学生数：已录取 + 报了他还没被别人录取的。"""
    r = con.execute(
        "SELECT COUNT(*) n FROM students s "
        "WHERE s.sid IN (SELECT sid FROM picks WHERE tid=?) "
        "   OR (s.sid IN (SELECT sid FROM choices WHERE tid=?) "
        "       AND s.sid NOT IN (SELECT sid FROM picks))",
        (tid, tid)).fetchone()
    return r["n"]


def change_student_teacher(sid: str, new_tid: str) -> tuple[bool, str]:
    """管理员：把已有导师的学生改派给另一位导师。返回 (成功?, 提示)。"""
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        s = con.execute("SELECT * FROM students WHERE sid=?", (sid,)).fetchone()
        t = con.execute("SELECT * FROM teachers WHERE tid=?", (new_tid,)).fetchone()
        if not s:
            con.execute("ROLLBACK")
            return False, "学生不存在"
        if not t:
            con.execute("ROLLBACK")
            return False, "导师不存在"
        old = con.execute(
            "SELECT p.tid, tt.name AS tname FROM picks p JOIN teachers tt ON tt.tid=p.tid "
            "WHERE p.sid=?", (sid,)).fetchone()
        if not old:
            con.execute("ROLLBACK")
            return False, "%s 还没有导师，请用「手动指派」" % s["name"]
        if old["tid"] == new_tid:
            con.execute("ROLLBACK")
            return False, "已经是 %s 的学生了" % t["name"]
        if not teacher_ok_for(t, s):
            con.execute("ROLLBACK")
            return False, "%s 不在该学生的可选名单里，或职称不符" % t["name"]
        if norm_type(s["type"]) == "MBA":
            n = con.execute(
                "SELECT COUNT(*) n FROM picks p JOIN students ss ON ss.sid=p.sid "
                "WHERE p.tid=? AND ss.type='MBA'", (new_tid,)).fetchone()["n"]
            if n >= t["mba_max"]:
                con.execute("ROLLBACK")
                return False, "%s 的 MBA 名额已满（%d/%d）" % (t["name"], n, t["mba_max"])
        else:
            n = con.execute(
                "SELECT COUNT(*) n FROM picks p JOIN students ss ON ss.sid=p.sid "
                "WHERE p.tid=? AND ss.type<>'MBA'", (new_tid,)).fetchone()["n"]
            if n >= t["quota_max"]:
                con.execute("ROLLBACK")
                return False, "%s 普硕名额已满（%d/%d）" % (t["name"], n, t["quota_max"])
        con.execute("UPDATE picks SET tid=?, ts=?, by_admin=1, source='admin' WHERE sid=?",
                    (new_tid, now(), sid))
        # 双方导师的确认人数同步（只改人数，不动确认时间）
        for _tid in (old["tid"], new_tid):
            if con.execute("SELECT 1 FROM teacher_confirm WHERE tid=?", (_tid,)).fetchone():
                con.execute("UPDATE teacher_confirm SET n=? WHERE tid=?",
                            (teacher_list_count_in(con, _tid), _tid))
        con.execute("INSERT INTO logs VALUES(?,?,?,?)",
                    (now(), "admin", "change_teacher",
                     "%s: %s -> %s" % (sid, old["tid"], new_tid)))
        con.execute("COMMIT")
        return True, "已把 %s 从 %s 改派给 %s" % (s["name"], old["tname"], t["name"])
    except Exception as e:                       # noqa: BLE001
        con.execute("ROLLBACK")
        return False, "失败：%s" % e
    finally:
        con.close()


def unmatched() -> list[sqlite3.Row]:
    with connect() as con:
        return con.execute(
            "SELECT s.* FROM students s LEFT JOIN picks p ON p.sid=s.sid "
            "WHERE p.sid IS NULL ORDER BY s.sid").fetchall()


def all_teachers():
    """全部导师的完整资料（学生浏览用）。"""
    with connect() as con:
        rows = con.execute("SELECT * FROM teachers ORDER BY tid").fetchall()
        picked = {r["tid"]: r["n"] for r in con.execute(
            "SELECT tid, COUNT(*) n FROM picks GROUP BY tid").fetchall()}
        ty = {r["tid"]: (r["nm"], r["mba"]) for r in con.execute(
            "SELECT t.tid, "
            "(SELECT COUNT(*) FROM picks p JOIN students s ON s.sid=p.sid "
            " WHERE p.tid=t.tid AND s.type='NM') AS nm, "
            "(SELECT COUNT(*) FROM picks p JOIN students s ON s.sid=p.sid "
            " WHERE p.tid=t.tid AND s.type='MBA') AS mba "
            "FROM teachers t").fetchall()}
    return [{
        "tid": t["tid"], "staff_id": (t["staff_id"] or ""),
        "name": t["name"], "title": t["title"],
        "research": t["research"] or "", "email": t["email"] or "",
        "office": t["office"] or "", "homepage": t["homepage"] or "",
        "intro": t["intro"] or "", "requirement": t["requirement"] or "",
        "quota_max": t["quota_max"], "quota_min": t["quota_min"], "mba_max": t["mba_max"],
        "picked": picked.get(t["tid"], 0),
        "nm": ty[t["tid"]][0], "mba": ty[t["tid"]][1],
        "directions": t["directions"],
    } for t in rows]


def all_students():
    """全部学生（只读浏览用），带是否已被录取。"""
    with connect() as con:
        rows = con.execute(
            "SELECT s.*, (SELECT tid FROM picks WHERE picks.sid=s.sid) AS picked_by, "
            "       (SELECT name FROM teachers WHERE teachers.tid=(SELECT tid FROM picks "
            "        WHERE picks.sid=s.sid)) AS picked_name "
            "FROM students s ORDER BY s.sid").fetchall()
    return rows


def progress() -> dict:
    with connect() as con:
        total = con.execute("SELECT COUNT(*) n FROM students").fetchone()["n"]
        picked = con.execute("SELECT COUNT(*) n FROM picks").fetchone()["n"]
        applied = con.execute("SELECT COUNT(DISTINCT sid) n FROM choices").fetchone()["n"]
        locked = con.execute("SELECT COUNT(*) n FROM picks WHERE source='locked'").fetchone()["n"]
    return {"学生总数": total, "已填报": applied, "已录取": picked, "锁档": locked,
            "未录取": total - picked, "阶段": get_phase()}


def student_claim(sid: str, tid: str) -> tuple[bool, str]:
    """调剂阶段：学生直接认领一位还有余额的导师（先到先得，事务内校验余额）。"""
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        phase = con.execute("SELECT value FROM config WHERE key='phase'").fetchone()["value"]
        if phase != "adjusting":
            con.execute("ROLLBACK")
            return False, "当前不是调剂阶段"
        s = con.execute("SELECT * FROM students WHERE sid=?", (sid,)).fetchone()
        t = con.execute("SELECT * FROM teachers WHERE tid=?", (tid,)).fetchone()
        if not s or not t:
            con.execute("ROLLBACK")
            return False, "学生或导师不存在"
        if not teacher_ok_for(t, s):
            con.execute("ROLLBACK")
            return False, "该导师不在你的可选名单里，或名额已满"
        if con.execute("SELECT 1 FROM picks WHERE sid=?", (sid,)).fetchone():
            con.execute("ROLLBACK")
            return False, "你已经分配过了"
        n = con.execute("SELECT COUNT(*) n FROM picks WHERE tid=?", (tid,)).fetchone()["n"]
        if n >= t["quota_max"]:
            con.execute("ROLLBACK")
            return False, "%s 已满（%d/%d）" % (t["name"], n, t["quota_max"])
        gate_stage, gate = quota_gate(s["type"])
        g = gate.get(tid)
        if g and not g["open"]:
            con.execute("ROLLBACK")
            if gate_stage == "below_min" and g["label"].startswith("已达下限"):
                return False, ("当前仍在补齐下限阶段，只能选还没达到下限的导师；%s 已达下限，暂不开放"
                               % t["name"])
            return False, "当前阶段不能选 %s（%s）" % (t["name"], g["label"])
        con.execute("INSERT INTO picks(sid,tid,ts,by_admin,source) VALUES(?,?,?,0,'claim')", (sid, tid, now()))
        con.execute("INSERT INTO logs VALUES(?,?,?,?)", (now(), sid, "claim", tid))
        con.execute("COMMIT")
        return True, "已选定 %s" % t["name"]
    except Exception as e:                       # noqa: BLE001
        con.execute("ROLLBACK")
        return False, "失败：%s" % e
    finally:
        con.close()


def upsert_students(rows: list[dict]) -> int:
    with connect() as con:
        for r in rows:
            con.execute(
                "INSERT INTO students(sid,name,type,direction,school,major,gpa,english,"
                "experience,award,phone,email,statement,note) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(sid) DO UPDATE SET name=excluded.name, type=excluded.type, "
                "direction=excluded.direction, school=excluded.school, major=excluded.major, "
                "gpa=excluded.gpa, english=excluded.english, experience=excluded.experience, "
                "award=excluded.award, phone=excluded.phone, email=excluded.email, "
                "statement=excluded.statement, note=excluded.note",
                (r["sid"], r["name"], norm_type(r["type"]), norm_dir(r["direction"]),
                 r.get("school"), r.get("major"), r.get("gpa"), r.get("english"),
                 r.get("experience"), r.get("award"), r.get("phone"), r.get("email"),
                 r.get("statement"), r.get("note")))
    return len(rows)


def upsert_teachers(rows: list[dict]) -> int:
    with connect() as con:
        for r in rows:
            con.execute(
                "INSERT INTO teachers(tid,name,title,directions,can_mba,quota_max,quota_min,"
                "mba_max,intro,research,requirement,office,email,homepage) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(tid) DO UPDATE SET name=excluded.name, title=excluded.title, "
                "directions=excluded.directions, can_mba=excluded.can_mba, "
                "quota_max=excluded.quota_max, quota_min=excluded.quota_min, "
                "mba_max=excluded.mba_max, intro=excluded.intro, research=excluded.research, "
                "requirement=excluded.requirement, office=excluded.office, "
                "email=excluded.email, homepage=excluded.homepage",
                (r["tid"], r["name"], r["title"], r["directions"], int(r["can_mba"]),
                 int(r["quota_max"]), int(r["quota_min"]), int(r["mba_max"]),
                 r.get("intro", ""), r.get("research", ""), r.get("requirement", ""),
                 r.get("office", ""), r.get("email", ""), r.get("homepage", "")))
    return len(rows)


def result_table() -> list[dict]:
    with connect() as con:
        rows = con.execute(
            "SELECT s.sid, s.name, s.type, s.direction, p.tid, t.name AS tname, p.source, "
            "       (SELECT rank FROM choices c WHERE c.sid=s.sid AND c.tid=p.tid) AS rank "
            "FROM students s LEFT JOIN picks p ON p.sid=s.sid "
            "LEFT JOIN teachers t ON t.tid=p.tid ORDER BY s.sid").fetchall()
    return [dict(r) for r in rows]


# ------------------------------------------------------------------ 演示数据
DEMO_TEACHERS = [
    ("T01", "张老师", "教授", "finance", 1, 6, 2, 3, "金融工程、资产定价"),
    ("T02", "王老师", "副教授", "finance", 1, 6, 2, 3, "公司金融、并购"),
    ("T03", "李老师", "副教授", "finance", 1, 6, 2, 3, "行为金融"),
    ("T04", "赵老师", "讲师", "finance", 0, 6, 2, 0, "金融计量"),
    ("T05", "陈老师", "讲师", "finance", 0, 6, 2, 0, "金融科技"),
    ("T06", "刘老师", "教授", "insurance", 1, 6, 2, 3, "精算、风险管理"),
    ("T07", "杨老师", "副教授", "insurance", 0, 6, 2, 0, "保险法"),
    ("T08", "黄老师", "副教授", "insurance", 0, 6, 2, 0, "医疗保险"),
    ("T09", "周老师", "讲师", "insurance", 0, 6, 2, 0, "保险精算"),
    ("T10", "吴老师", "讲师", "insurance", 0, 6, 2, 0, "风险管理"),
    ("T11", "徐老师", "教授", "finance;insurance", 1, 6, 2, 3, "跨领域：金融+保险"),
    ("T12", "孙老师", "副教授", "finance;insurance", 0, 6, 2, 0, "跨领域：保险+金融"),
]


def seed_demo() -> str:
    import random
    random.seed(11)
    RESEARCH = {"T01": "资产定价、金融工程", "T02": "公司金融、并购重组", "T03": "行为金融、投资者情绪",
                "T04": "金融计量、时间序列", "T05": "金融科技、数字支付",
                "T06": "精算学、寿险定价", "T07": "保险法、保险合同",
                "T08": "医疗保险、健康经济", "T09": "非寿险精算", "T10": "风险管理、巨灾保险",
                "T11": "金融与保险跨学科", "T12": "保险资金运用、资产负债管理"}
    SCHOOLS = ["西南财经大学", "四川大学", "重庆大学", "中南财经政法大学", "对外经贸大学"]
    MAJORS = ["金融学", "保险学", "经济学", "统计学", "数学与应用数学"]
    EXP = ["校级科研项目 1 项", "券商研究所实习 3 个月", "银行风险管理部实习", "保险精算部实习 2 个月",
           "参与导师课题，负责数据清洗", "全国大学生数学建模竞赛省奖"]
    STMT = ["希望在资产定价方向做实证研究", "对保险科技与定价感兴趣",
            "计划研究家庭资产配置", "关注风险管理与监管政策",
            "希望做金融计量方向的应用研究"]
    with connect() as con:
        con.execute("DELETE FROM choices")
        con.execute("DELETE FROM picks")
        con.execute("DELETE FROM students")
        con.execute("DELETE FROM teachers")
        for i, row in enumerate(DEMO_TEACHERS):
            tid, name, title, dr, can_mba, qmax, qmin, mmax, intro = row
            con.execute(
                "INSERT INTO teachers(tid,name,title,directions,can_mba,quota_max,quota_min,"
                "mba_max,intro,research,requirement,office,email,homepage) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, name, title, dr, can_mba, qmax, qmin, mmax, intro,
                 RESEARCH.get(tid, intro),
                 "要求：修过计量经济学；能读英文文献" if i % 2 == 0 else "要求：有实证研究兴趣",
                 "格致楼 12%02d" % (10 + i),
                 "%s@swufe.edu.cn" % tid.lower(),
                 "https://faculty.example.edu/%s" % tid.lower()))
        n = 0
        for direction in ("finance", "insurance"):
            for _ in range(30 if direction == "finance" else 27):
                n += 1
                con.execute(
                    "INSERT INTO students(sid,name,type,direction,school,major,gpa,english,"
                    "experience,award,phone,email,statement) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("S%03d" % n, "学生%d" % n, "NM", direction,
                     random.choice(SCHOOLS), random.choice(MAJORS),
                     "%.2f/4.0" % random.uniform(3.1, 3.9),
                     random.choice(["CET-6 512", "CET-6 558", "雅思 6.5", "CET-6 486"]),
                     random.choice(EXP), random.choice(["校级一等奖学金", "国家励志奖学金", "无"]),
                     "138%08d" % random.randint(0, 99999999),
                     "s%03d@stu.example.edu" % n,
                     random.choice(STMT)))
        for _ in range(8):
            n += 1
            con.execute(
                "INSERT INTO students(sid,name,type,direction,school,major,gpa,english,"
                "experience,award,phone,email,statement) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("S%03d" % n, "学生%d" % n, "MBA", random.choice(["finance", "insurance"]),
                 random.choice(SCHOOLS), random.choice(MAJORS), "—", "—",
                 "金融行业工作 4 年，信贷管理", "公司优秀员工",
                 "139%08d" % random.randint(0, 99999999),
                 "s%03d@mba.example.edu" % n,
                 "希望把工作经验与风险管理研究结合"))
    return "已生成 12 位导师、65 名学生（含档案信息），未填志愿"


if __name__ == "__main__":
    init_db()
    print("数据库初始化完成:", DB_PATH)
    print(seed_demo())
    print(progress())

def teacher_students(tid: str):
    """选了该导师的学生（已锁定 + 报了志愿），合并去重。

    status: locked = 已确认锁定；picked = 已被我录取；applied = 报了我的志愿待定
    已被其他导师录取的学生不返回。
    """
    with connect() as con:
        rows = con.execute(
            "SELECT s.sid, s.name, s.type, s.direction, s.major, s.statement, "
            "       s.school, s.gpa, s.english, s.experience, s.award, s.phone, s.email, "
            "       (SELECT rank FROM choices WHERE choices.sid=s.sid AND choices.tid=?) AS rank, "
            "       p.tid AS pick_tid, p.source AS pick_source, p.ts AS pick_ts "
            "FROM students s LEFT JOIN picks p ON p.sid=s.sid "
            "WHERE p.tid=? OR s.sid IN (SELECT sid FROM choices WHERE tid=?) "
            "ORDER BY s.sid", (tid, tid, tid)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if d["pick_tid"] and d["pick_tid"] != tid:
            continue                      # 已被别人录取，不展示
        if d["pick_tid"] == tid:
            d["status"] = "locked" if (d["pick_source"] or "") == "locked" else "picked"
        else:
            d["status"] = "applied"
        out.append(d)
    out.sort(key=lambda x: (x["status"] == "applied", x["rank"] or 99, x["sid"]))
    return out

def student_allow(stu):
    """按学生所在名单判断它能选谁。

    返回 (mode, allowed_tids, info)
      mode = "fill"   → 阶段一，只能选未达下限的
      mode = "open"   → 阶段二，可选已达下限且未满的
      mode = "none"   → 无可选
    """
    pool = pool_for_student(stu)
    con = connect()
    try:
        pools = load_pools(con)
        gate = quota_gate(stu["type"])[1]
    finally:
        con.close()
    mine = [t for t, ps in pools.items() if pool in ps]
    needy = [t for t in mine if t in gate and gate[t]["n"] < gate[t]["min"]]
    if needy:
        return "fill", set(needy), len(mine)
    # 阶段二：已达下限且还有名额（不依赖全局阶段，各名单独立判断）
    ready = [t for t in mine
             if t in gate and gate[t]["eligible"]
             and gate[t]["n"] >= gate[t]["min"]
             and gate[t]["n"] < gate[t]["max"]]
    return "open", set(ready), len(mine)

# ------------------------------------------------------------------ 导师确认名单
def teacher_confirm(tid: str, n=None):
    """导师确认自己的学生名单无误。记录确认时间与当时人数。
    n 为空时按已锁定人数计；传入 n 时用传入值（页面上的学生总数）。"""
    con = connect()
    try:
        if n is None:
            n = con.execute("SELECT COUNT(*) FROM picks WHERE tid=?", (tid,)).fetchone()[0]
        con.execute(
            "INSERT INTO teacher_confirm(tid, ts, n) VALUES(?,?,?) "
            "ON CONFLICT(tid) DO UPDATE SET ts=excluded.ts, n=excluded.n",
            (tid, now(), n))
        con.commit()
        return True, "已确认名单（%d 人）" % n
    finally:
        con.close()


def teacher_confirm_sync(tid: str, n: int):
    """名单人数变化后，静默同步确认记录里的人数（不改确认时间）。"""
    con = connect()
    try:
        con.execute("UPDATE teacher_confirm SET n=? WHERE tid=?", (n, tid))
        con.commit()
    finally:
        con.close()


def teacher_confirm_info(tid: str):
    """该导师的确认记录，没有则返回 None。"""
    with connect() as con:
        r = con.execute("SELECT * FROM teacher_confirm WHERE tid=?", (tid,)).fetchone()
    return dict(r) if r else None


def confirm_board():
    """管理员导出用：每位导师的名单与确认状态。"""
    con = connect()
    try:
        pools = load_pools(con)
        rows = con.execute(
            "SELECT t.tid, t.name, t.staff_id, t.title, t.quota_max, "
            "  (SELECT COUNT(*) FROM picks p WHERE p.tid=t.tid) AS n, "
            "  c.ts AS confirm_ts, c.n AS confirm_n "
            "FROM teachers t LEFT JOIN teacher_confirm c ON c.tid=t.tid "
            "ORDER BY t.tid").fetchall()
    finally:
        con.close()
    out = []
    for r in rows:
        d = dict(r)
        ps = pools.get(d["tid"], set())
        d["pool"] = "/".join(POOL_LABEL[p] for p in ("finance", "insurance", "mba") if p in ps)
        d["confirmed"] = "是" if d["confirm_ts"] else "否"
        out.append(d)
    return out
