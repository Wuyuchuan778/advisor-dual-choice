# -*- coding: utf-8 -*-
"""导师双选系统 · 界面（Streamlit + SQLite，支持多人同时访问）。

启动：  streamlit run app.py
局域网：同一 WiFi 下，学生访问 http://<老师电脑IP>:8501
"""
from __future__ import annotations

import io
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).parent))
import db  # noqa: E402

st.set_page_config(page_title="导师双选系统", page_icon="", layout="wide")
db.init_db()

PHASE_LABEL = {"filling": "① 学生填报中", "picking": "② 导师挑选中",
               "adjusting": "③ 调剂中", "closed": "已结束"}
import os
ADMIN_PIN = os.environ.get("ADMIN_PIN", "1234")

def _cut(text, n=26):
    """表格里显示研究方向，太长的截断。"""
    t = (text or "").strip()
    if not t:
        return "—"
    return t if len(t) <= n else t[:n] + "…"


RESUME_DIR = Path(__file__).parent / "resumes"


def resume_of(sid: str):
    """学号 → 简历文件路径（文件名规则：学号_姓名.ext）。"""
    if not sid or not RESUME_DIR.exists():
        return None
    sid = str(sid).strip()
    for f in RESUME_DIR.iterdir():
        if f.is_file() and f.name.startswith(sid + "_"):
            return f
    return None


def save_resume(sid: str, name: str, up) -> tuple:
    """保存学生上传的简历，覆盖该学号的旧简历。返回 (成功?, 提示)。"""
    try:
        RESUME_DIR.mkdir(exist_ok=True)
        suffix = Path(up.name).suffix.lower()
        if suffix not in (".pdf", ".doc", ".docx"):
            return False, "只支持 PDF / Word 文件（.pdf / .doc / .docx）"
        data = bytes(up.getbuffer())
        if len(data) > 20 * 1024 * 1024:
            return False, "文件太大，请控制在 20 MB 以内"
        if len(data) == 0:
            return False, "文件是空的"
        for old in list(RESUME_DIR.iterdir()):
            if old.is_file() and old.name.startswith(str(sid).strip() + "_"):
                old.unlink()
        target = RESUME_DIR / ("%s_%s%s" % (str(sid).strip(), name.strip(), suffix))
        target.write_bytes(data)
        return True, "简历已上传（%.0f KB）" % (len(data) / 1024)
    except Exception as e:
        return False, "保存失败：%s" % e


def has_resume(sid: str) -> str:
    return "✓" if resume_of(sid) else "—"


def show_resume(sid: str, key: str, compact: bool = False):
    """在页面上放一个简历下载按钮；没有简历时给提示。"""
    p = resume_of(sid)
    if p is None:
        if not compact:
            st.caption("📄 简历：未提交")
        return
    try:
        data = p.read_bytes()
    except Exception:
        st.caption("📄 简历文件读取失败")
        return
    st.download_button(
        "📄 下载简历 %s（%.0f KB）" % (p.suffix.upper().lstrip("."), len(data) / 1024),
        data, file_name=p.name, key="res_%s_%s" % (key, sid),
        use_container_width=compact)

def parse_tsv(text: str) -> pd.DataFrame:
    text = text.strip("\n")
    if not text:
        return pd.DataFrame()
    for sep in ("\t", ",", "，", ";"):
        try:
            df = pd.read_csv(io.StringIO(text), sep=sep, engine="python", dtype=str)
            if df.shape[1] > 1:
                return df
        except Exception:                       # noqa: BLE001
            continue
    return pd.DataFrame()


def to_csv(df: pd.DataFrame) -> bytes:
    return df.to_csv(index=False).encode("utf-8-sig")


phase = db.get_phase()
prog = db.progress()

st.sidebar.title("导师双选")
st.sidebar.caption("当前阶段：**%s**" % PHASE_LABEL.get(phase, phase))
st.sidebar.divider()

# ---------- 进入系统先选身份 ----------
if "role" not in st.session_state or not st.session_state.get("role"):
    st.title("导师双选系统")
    st.write("请先选择你的身份")
    st.write("")
    _c1, _c2, _c3 = st.columns(3)
    if _c1.button("🎓  我是学生", use_container_width=True, type="primary",
                  key="pick_student"):
        st.session_state.role = "学生"
        st.rerun()
    if _c2.button("👨‍🏫  我是导师", use_container_width=True,
                  key="pick_teacher"):
        st.session_state.role = "导师"
        st.rerun()
    if _c3.button("🔧  管理员", use_container_width=True,
                  key="pick_admin"):
        st.session_state.role = "管理员"
        st.rerun()
    st.write("")
    st.caption("学生用学号登录，导师用学校工号登录，管理员用密码登录。")
    st.stop()

role = st.session_state.role
st.sidebar.caption("当前身份：**%s**" % role)
if st.sidebar.button("切换身份", use_container_width=True):
    st.session_state.pop("role", None)
    st.session_state.pop("sid", None)
    st.session_state.pop("tid", None)
    st.rerun()

if role == "管理员":
    pin = st.sidebar.text_input("管理员密码", type="password", value="")
    if pin != ADMIN_PIN:
        st.sidebar.caption("管理模式")
        st.info("▶ 左侧输入管理员密码后可：切换阶段、导入名单、查看进度、手动调剂、导出结果。")
        st.stop()

def render_teacher_directory(stu):
    """导师名录：无论是否锁档、是否在填报阶段，学生都能查看导师资料。"""
    data = db.all_teachers()
    if not data:
        st.info("暂无导师资料。")
        return
    # 只看自己名单内的导师，且只保留「当前能选」的
    _pool = db.pool_for_student(stu)
    _con = db.connect()
    try:
        _pools = db.load_pools(_con)
    finally:
        _con.close()
    data = [d for d in data if _pool in _pools.get(d["tid"], set())]
    _mode0, _allow0, _ = db.student_allow(stu)
    data = [d for d in data if d["tid"] in _allow0]
    st.caption("只显示你当前能选的导师（%s）。想看全部导师请找管理员。"
               % ("未达下限的导师" if _mode0 == "fill" else "已达下限且还有名额的导师"))
    if not data:
        st.info("你的名单里暂无导师资料。")
        return
    stage, gate = db.quota_gate(stu["type"])
    total = len(data)
    q = st.text_input("搜索导师（姓名或工号）", key="dir_q_%s" % stu["sid"])
    if q.strip():
        kw = q.strip()
        data = [d for d in data
                if kw in str(d["tid"]) or kw in (d["name"] or "")
                or kw in (d["research"] or "")]
    if not data:
        st.warning("没有匹配「%s」的导师。" % q.strip())
        return
    if q.strip():
        st.subheader("导师名录（匹配 %d 位 / 共 %d 位）" % (len(data), total))
    else:
        st.subheader("导师名录（%d 位）" % total)
    if stage == "below_min":
        needy = [d["name"] for d in data if gate[d["tid"]]["label"].startswith("未达下限")]
        st.caption("可选导师（尚未达下限）：%s" % "、".join(needy))
    else:
        st.success("所有导师均已达到人数下限，现在可以选**已达下限但未招满**的导师。")
    def _st(tid):
        g = gate[tid]
        if not g["eligible"]:
            return "无资格"
        if g["n"] >= g["max"]:
            return "已满"
        if g["n"] < g["min"]:
            return "缺 %d 人" % (g["min"] - g["n"])
        return "余 %d 个" % (g["max"] - g["n"])

    df = pd.DataFrame([{
        "工号": (d["staff_id"] or d["tid"]), "姓名": d["name"], "职称": d["title"],
        "研究方向": d["research"] or "—",
        "普硕 2–4": "%d/%d" % (d["nm"], d["quota_max"]),
        "MBA 1–3": ("%d/%d" % (d["mba"], d["mba_max"])) if gate[d["tid"]]["eligible"] else "不可带",
        "名额状态": _st(d["tid"]),
        "当前可选": "可以选择" if gate[d["tid"]]["open"] else "—",
    } for d in data])
    st.dataframe(df, use_container_width=True, hide_index=True, height=280)

    labels = ["%s %s" % (d["tid"], d["name"]) for d in data]
    sel = st.selectbox("查看导师详细资料", labels, key="dir_sel_%s" % stu["sid"])
    d = data[labels.index(sel)]
    st.markdown("**%s　%s**" % (d["name"], d["title"]))
    if d["research"]:
        st.write("**研究方向**：%s" % d["research"])
    c1, c2 = st.columns(2)
    with c1:
        st.write("**办公室**：%s" % (d["office"] or "—"))
    with c2:
        st.write("**邮箱**：%s" % (d["email"] or "—"))
    if d["homepage"]:
        st.write("**官网页面**：[%s](%s)" % (d["homepage"], d["homepage"]))
    remain = d["quota_max"] - d["picked"]
    st.caption("名额 %d–%d ｜ 已录取 %d ｜ %s"
               % (d["quota_min"], d["quota_max"], d["picked"],
                  ("剩余 %d 个名额" % remain) if remain >= 0 else "已超出上限 %d 人" % (-remain)))


# ================================================================== 学生
if role == "学生":
    st.title("学生端")
    if "sid" not in st.session_state:
        with st.form("stu_login"):
            c1, c2 = st.columns(2)
            sid = c1.text_input("学号")
            name = c2.text_input("姓名")
            if st.form_submit_button("登录", type="primary"):
                s = db.login_student(sid, name)
                if s:
                    st.session_state.sid = s["sid"]
                    st.rerun()
                else:
                    st.error("学号与姓名不匹配")
        st.stop()

    stu = None
    with db.connect() as con:
        stu = con.execute("SELECT * FROM students WHERE sid=?", (st.session_state.sid,)).fetchone()
    if stu is None:
        st.error("找不到你的信息，请联系管理员")
        st.stop()

    st.success("已登录：**%s　%s**（%s ｜ %s）" % (
        stu["sid"], stu["name"],
        "普通硕士" if stu["type"] == "NM" else "MBA",
        "金融" if stu["direction"] == "finance" else "保险"))
    if st.button("退出登录"):
        st.session_state.pop("sid", None)
        st.rerun()

    # ---------------- 我的简历 ----------------
    st.divider()
    st.subheader("我的简历")
    _rp = resume_of(stu["sid"])
    if _rp is not None:
        st.success("✅ 已上传简历")
        show_resume(stu["sid"], "stu")
        st.caption("导师和管理员都能看到。要换一份，重新上传即可覆盖。")
    else:
        st.info("还没有上传简历。上传后导师可以看到。")
    _up = st.file_uploader("上传简历（PDF / Word）", type=["pdf", "doc", "docx"],
                           key="stu_resume_up")
    if _up is not None:
        if st.button("📤 保存简历", type="primary", key="save_resume"):
            ok, msg = save_resume(stu["sid"], stu["name"], _up)
            (st.success if ok else st.error)(msg)
            if ok:
                st.rerun()

    pick = db.my_pick(stu["sid"])
    if pick and db.is_locked(stu["sid"]):
        st.divider()
        st.subheader("你已确认的导师")
        c1, c2 = st.columns([1, 1])
        with c1:
            st.markdown("**我的信息**")
            st.write("学号：%s" % stu["sid"])
            st.write("姓名：%s" % stu["name"])
            st.write("类别：%s" % ("普通硕士" if stu["type"] == "NM" else "MBA"))
            st.write("专业：%s" % (stu["major"] or "—"))
            st.write("研究方向：%s" % (stu["statement"] or "—"))
        with c2:
            st.markdown("**我的导师**")
            st.write("姓名：**%s**" % pick["name"])
            st.write("职称：%s" % pick["title"])
            with db.connect() as _c:
                _t = _c.execute("SELECT * FROM teachers WHERE tid=?", (pick["tid"],)).fetchone()
            if _t:
                st.write("研究方向：%s" % (_t["research"] or "—"))
                st.write("办公室：%s" % (_t["office"] or "—"))
                st.write("邮箱：%s" % (_t["email"] or "—"))
        st.info("导师已确认，档案已锁定。**不能再修改志愿**，也不能在调剂阶段另选导师。"
                "如需调整，请联系管理员。")
        st.caption("锁定时间：%s" % pick["ts"])
        st.divider()
        render_teacher_directory(stu)
        st.stop()
    st.divider()

    # ---------------- 阶段一：填报
    if phase == "filling":
        st.subheader("① 选择导师（1–2 个志愿）")
        _stage, _gate = db.quota_gate(stu["type"])
        board = db.teacher_board(stu)
        df = pd.DataFrame([b for b in board if b["_eligible"]])
        _mode, _allow, _pool_n = db.student_allow(stu)
        _need = _allow if _mode == "fill" else set()
        _open_ok = _allow if _mode == "open" else set()
        # 两阶段：还有导师没达到下限时只能选未达下限的；全部达到后才放开其余
        df = df[df["tid"].isin(_allow)] if not df.empty else df
        if df.empty:
            st.warning("当前阶段没有你可选的导师，请稍后再看，或联系管理员。")
        else:
            pool_txt = {"finance": "金融类", "insurance": "保险类", "mba": "金融MBA"}
            st.caption("你所在名单：%s（共 %d 位）｜ 当前可投 %d 位导师"
                       % (pool_txt.get(db.pool_for_student(stu), "—"), _pool_n, len(df)))
            df["下限缺口"] = df["tid"].map(
                lambda t: ("缺 %d 人" % (_gate[t]["min"] - _gate[t]["n"]))
                if _gate[t]["n"] < _gate[t]["min"] else "已达下限")
            cols = ["工号", "导师", "职称", "名单", "下限缺口", "名额上限",
                    "已报名", "已录取", "剩余", "研究方向"]
            st.dataframe(df[cols], use_container_width=True, hide_index=True)

            mine = db.my_choices(stu["sid"])
            pickable = df.to_dict("records")
            opts = ["（不填）"] + ["%s %s" % (b["工号"], b["导师"]) for b in pickable]
            _l2t = {o: b["tid"] for o, b in zip(opts[1:], pickable)}
            ids = [""] + [b["tid"] for b in pickable]
            cur = [r["tid"] for r in mine] + [""] * 2
            with st.form("save_choices"):
                c1, c2 = st.columns(2)
                choices = []
                for i, col in enumerate((c1, c2)):
                    default = ids.index(cur[i]) if cur[i] in ids else 0
                    v = col.selectbox("志愿 %d" % (i + 1), opts, index=default, key="ch%d" % i)
                    choices.append("" if v.startswith("（") else _l2t[v])
                if st.form_submit_button("保存志愿", type="primary"):
                    ok, msg = db.save_choices(stu["sid"], choices)
                    (st.success if ok else st.error)(msg)
                    if ok:
                        st.rerun()

            st.divider()
            st.subheader("导师档案（选一个看详情）")
            all_b = db.teacher_board(stu)
            recs_all = sorted(all_b, key=lambda x: (not x["_eligible"], x["工号"]))
            labels = ["%s %s%s" % (b["工号"], b["导师"], "" if b["_eligible"] else "（不可选）")
                      for b in recs_all]
            sel = st.selectbox("导师", labels, key="teacher_detail")
            b = recs_all[labels.index(sel)]
            _is_mba = (stu["type"] == "MBA")
            k1, k2, k3, k4 = st.columns(4)
            if _is_mba:
                k1.metric("MBA 名额上限", b["MBA上限"])
                k2.metric("已带 MBA", b["已带MBA"])
                k3.metric("剩余 MBA 名额", max(0, b["MBA上限"] - b["已带MBA"]))
            else:
                k1.metric("普硕名额上限", b["普硕上限"])
                k2.metric("已带普硕", b["已带普硕"])
                k3.metric("剩余普硕名额", max(0, b["普硕上限"] - b["已带普硕"]))
            k4.metric("已报名", b["已报名"])
            _why = ""
            if not b["_eligible"]:
                if _is_mba and ("讲师" in str(b["职称"]) or "助理教授" in str(b["职称"])):
                    _why = "（MBA 需副教授及以上）"
                elif _is_mba and "MBA" not in str(b["名单"]):
                    _why = "（不在 MBA 名单）"
                elif not _is_mba and "金融" not in str(b["名单"]) and "保险" not in str(b["名单"]):
                    _why = "（不在你所在名单）"
                else:
                    _why = "（名额已满）"
            st.write("**职称**：%s　｜　**方向**：%s　｜　**可带 MBA**：%s　｜　%s"
                     % (b["职称"], b["方向"], b["可带MBA"],
                        "**你可以选**" if b["_eligible"] else "**你不可选**" + _why))
            st.caption("名额统计：普硕 %d/%d（已带/上限）｜ MBA %d/%d"
                       % (b["已带普硕"], b["普硕上限"], b["已带MBA"], b["MBA上限"]))
            st.write("**研究方向**：%s" % (b["研究方向"] or "—"))
            st.write("**招生要求**：%s" % (b["招生要求"] or "—"))
            st.write("**简介**：%s" % (b["简介"] or "—"))
            st.caption("办公室：%s　｜　邮箱：%s　｜　主页：%s"
                       % (b["办公室"] or "—", b["邮箱"] or "—", b["主页"] or "—"))

    # ---------------- 阶段二：等待导师挑选
    elif phase == "picking":
        st.subheader("② 等待导师挑选")
        _mine = db.my_choices(stu["sid"])
        if pick:
            st.success("你已被 **%s** 录取" % pick["name"])
            st.caption("锁定时间：%s" % pick["ts"])
        elif _mine:
            st.write("你填的志愿：")
            for r in _mine:
                st.write("· 志愿%d：**%s**（%s）" % (r["rank"], r["name"], r["title"]))
            st.info("导师正在挑选，请稍后刷新本页查看结果。")
            if st.button("🔄 刷新结果", key="refresh_pick"):
                st.rerun()
        else:
            st.warning("你还**没有**填报志愿。")
            st.write("现在处于「导师挑选」阶段，学生端不能再提交志愿。")
            st.caption("请联系管理员说明情况；进入调剂阶段后，你也可以在这里直接选还有名额的导师。")

    # ---------------- 阶段三：调剂
    elif phase == "adjusting":
        st.subheader("③ 调剂")
        if pick:
            st.success("你已被 **%s** 录取" % pick["name"])
        else:
            _mode2, _allow, _pool_n2 = db.student_allow(stu)
            if st.button("🔄 刷新名额", key="refresh_adj"):
                st.rerun()
            board = [b for b in db.teacher_board(stu)
                     if b["_eligible"] and b["剩余"] > 0 and b["tid"] in _allow]
            if not board:
                st.error("当前阶段没有你可选的导师，请联系管理员手动安排。")
            else:
                _df = pd.DataFrame(board)
                _df["研究方向"] = [_cut(x) for x in _df["研究方向"]]
                st.dataframe(_df[["工号", "导师", "职称", "名单", "已录取", "剩余", "研究方向"]],
                             use_container_width=True, hide_index=True)
                with st.form("claim"):
                    _opts = ["%s %s（剩余 %d）" % (b["工号"], b["导师"], b["剩余"])
                             for b in board]
                    _l2t2 = {o: b["tid"] for o, b in zip(_opts, board)}
                    opt = st.selectbox("选择一位导师", _opts)
                    if st.form_submit_button("确认选择", type="primary"):
                        tid = _l2t2[opt]
                        ok, msg = db.student_claim(stu["sid"], tid)
                        (st.success if ok else st.error)(msg)
                        if ok:
                            st.rerun()

    else:
        st.subheader("结果")
        if pick:
            st.success("你的导师：**%s**（%s）" % (pick["name"], pick["title"]))
        else:
            st.warning("未分配，请联系管理员。")

    st.divider()
    render_teacher_directory(stu)

# ================================================================== 导师
elif role == "导师":
    st.title("导师端")
    if "tid" not in st.session_state:
        with st.form("tea_login"):
            c1, c2 = st.columns(2)
            tid = c1.text_input("工号", help="输入学校工号，如 20260042")
            name = c2.text_input("姓名")
            if st.form_submit_button("登录", type="primary"):
                t = db.login_teacher(tid, name)
                if t:
                    st.session_state.tid = t["tid"]
                    st.rerun()
                else:
                    st.error("工号与姓名不匹配，请用学校工号")
        st.stop()

    with db.connect() as con:
        t = con.execute("SELECT * FROM teachers WHERE tid=?", (st.session_state.tid,)).fetchone()
    if t is None:
        st.error("找不到你的信息")
        st.stop()

    my_students = db.teacher_students(t["tid"])
    locked_n = sum(1 for x in my_students if x["status"] in ("locked", "picked"))
    _sid = t["staff_id"] or t["tid"]
    st.success("**%s**（%s ｜ 工号 %s ｜ 名额 %d–%d ｜ 已确定 %d ｜ 共 %d 人选我）"
               % (t["name"], t["title"], _sid, t["quota_min"], t["quota_max"],
                  locked_n, len(my_students)))
    _c1, _c2 = st.columns([1, 1])
    if _c1.button("🔄 刷新名单", key="refresh_teacher"):
        st.rerun()
    if _c2.button("退出登录"):
        st.session_state.pop("tid", None)
        st.rerun()

    st.divider()
    st.subheader("选了我的学生（%d 人）" % len(my_students))
    if not my_students:
        st.info("目前还没有学生选你。")
        _cf0 = db.teacher_confirm_info(t["tid"])
        if _cf0:
            st.success("✅ 您已确认名单（共 0 人）。")
        else:
            if st.button("✅ 确认名单无误（0 人）", type="primary", key="doconfirm0"):
                db.teacher_confirm(t["tid"], 0)
                st.rerun()
            st.caption("确认后管理员可以看到你已经核对过。")
    else:
        STATUS_TXT = {"locked": "已确认", "picked": "已录取", "applied": "报了志愿"}
        df = pd.DataFrame([{
            "学号": x["sid"], "姓名": x["name"],
            "类别": "MBA" if x["type"] == "MBA" else "普通硕士",
            "方向": "金融" if x["direction"] == "finance" else "保险",
            "专业": x["major"] or "—",
            "志愿序": x["rank"] if x["rank"] else "—",
            "状态": STATUS_TXT.get(x["status"], x["status"]),
            "研究方向": x["statement"] or "—",
            "简历": has_resume(x["sid"]),
        } for x in my_students])
        st.dataframe(df, use_container_width=True, hide_index=True)

        # ---- 名单确认 ----
        st.write("")
        _cf = db.teacher_confirm_info(t["tid"])
        _total_n = len(my_students)
        if _cf:
            if _cf["n"] != _total_n:
                db.teacher_confirm_sync(t["tid"], _total_n)
                _cf = db.teacher_confirm_info(t["tid"])
            st.success("✅ 您已确认名单（共 %d 人，%s）。"
                       % (_total_n, (_cf["ts"] or "")[:16]))
        else:
            st.warning("名单还没确认。请核对上面的人数和姓名，无误后点下面的按钮。")
            if st.button("✅ 确认名单无误", type="primary", key="doconfirm"):
                db.teacher_confirm(t["tid"], _total_n)
                st.rerun()

        labels_s = ["%s %s（%s）" % (x["sid"], x["name"], STATUS_TXT.get(x["status"], ""))
                    for x in my_students]
        sel_s = st.selectbox("查看学生档案", labels_s, key="teacher_stu_detail")
        x = my_students[labels_s.index(sel_s)]
        st.write("**%s　%s**（%s ｜ %s ｜ %s）"
                 % (x["sid"], x["name"],
                    "MBA" if x["type"] == "MBA" else "普通硕士",
                    "金融" if x["direction"] == "finance" else "保险",
                    STATUS_TXT.get(x["status"], "")))
        st.write("**本科**：%s　%s　｜　**GPA**：%s　｜　**英语**：%s"
                 % (x["school"] or "—", x["major"] or "—",
                    x["gpa"] or "—", x["english"] or "—"))
        st.write("**科研/实习**：%s" % (x["experience"] or "—"))
        st.write("**获奖**：%s" % (x["award"] or "—"))
        st.write("**研究方向**：%s" % (x["statement"] or "—"))
        st.caption("联系方式：%s　｜　%s" % (x["phone"] or "—", x["email"] or "—"))
        show_resume(x["sid"], "tstu")

        if phase == "picking":
            pool = [y for y in my_students if y["status"] == "applied"]
            if not pool:
                st.info("没有待录取的学生（报你志愿的都已处理）。")
            else:
                st.caption("勾选即录取；未勾选的会进入调剂。名额上限 %d 人，MBA 最多 %d 人。"
                           % (t["quota_max"], t["mba_max"]))
                labels_p = ["%s %s（%s，志愿%s）"
                            % (y["sid"], y["name"],
                               "MBA" if y["type"] == "MBA" else "普通硕士", y["rank"] or "—")
                            for y in pool]
                with st.form("pick"):
                    chosen = st.multiselect("录取这些学生", labels_p)
                    if st.form_submit_button("保存录取结果", type="primary"):
                        sids = [c.split()[0] for c in chosen]
                        ok, msg = db.save_picks(t["tid"], sids)
                        (st.success if ok else st.error)(msg)
                        if ok:
                            st.rerun()
        else:
            st.info("当前阶段：%s —— 现在不能修改录取结果。" % PHASE_LABEL.get(phase, phase))

# ================================================================== 管理员
else:
    st.title("管理员")
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("学生总数", prog["学生总数"])
    c2.metric("已锁定", prog.get("锁档", 0))
    c3.metric("已填报", prog["已填报"])
    c4.metric("已录取", prog["已录取"])
    c5.metric("未录取", prog["未录取"])

    st.subheader("阶段控制")
    cols = st.columns(4)
    for col, (key, label) in zip(cols, PHASE_LABEL.items()):
        if col.button(label, disabled=(phase == key), use_container_width=True):
            db.set_phase(key)
            st.rerun()
    st.caption("顺序：① 学生填报 → ② 导师挑选 → ③ 调剂 → 已结束。切换会立刻对学生端生效。")

    st.divider()
    st.subheader("导师看板（全部 %d 位）" % len(db.teacher_board()))

    def _fill_status(row):
        mba = "MBA" in str(row["名单"])
        n = row["已录取"]
        lo = 0 if mba else 2
        if n < lo:
            return "未达下限（差 %d）" % (lo - n)
        if n >= row["名额上限"]:
            return "已满"
        return "已达下限"

    _all = db.teacher_board()
    _rows = [{
        "工号": b["工号"], "导师": b["导师"], "职称": b["职称"], "名单": b["名单"],
        "已带普硕": b["已带普硕"], "普硕上限": b["普硕上限"],
        "已带MBA": b["已带MBA"], "MBA上限": b["MBA上限"],
    } for b in _all]
    board = pd.DataFrame(_rows)
    st.dataframe(board, use_container_width=True, hide_index=True, height=380)
    _short = sum(1 for r in _rows if r["已带普硕"] < 2)
    _full = sum(1 for r in _rows if r["已带普硕"] >= r["普硕上限"])
    st.caption("普硕未达下限(不足 2 人) %d 位｜普硕已满 %d 位｜其余已达下限但还有名额"
               % (_short, _full))

    st.subheader("学生简历")
    _con = db.connect()
    try:
        _all_stu = _con.execute(
            "SELECT sid, name, type, direction FROM students ORDER BY sid").fetchall()
    finally:
        _con.close()
    _with_r = [s for s in _all_stu if resume_of(s["sid"])]
    st.caption("已上传 %d 份 / 共 %d 人（学生上传后这里会实时更新）" % (len(_with_r), len(_all_stu)))
    _q = st.text_input("查简历：输入学号或姓名", key="admin_res_q")
    if _q.strip():
        _qp = _q.strip()
        _hits = [s for s in _all_stu if _qp in s["sid"] or _qp in (s["name"] or "")]
        if not _hits:
            st.info("没找到这个学生")
        for _s in _hits[:10]:
            _rp = resume_of(_s["sid"])
            st.write("**%s　%s**（%s ｜ %s）" % (
                _s["sid"], _s["name"],
                "MBA" if _s["type"] == "MBA" else "普通硕士",
                "金融" if _s["direction"] == "finance" else "保险"))
            if _rp is None:
                st.caption("📄 简历：未提交")
            else:
                show_resume(_s["sid"], "adminq")
    if _with_r:
        _opts_r = ["%s %s" % (s["sid"], s["name"]) for s in _with_r]
        _sel_r = st.selectbox("已上传的简历（选一个下载）", _opts_r, key="admin_res_sel")
        _row_r = _with_r[_opts_r.index(_sel_r)]
        show_resume(_row_r["sid"], "adminsel")

    st.divider()
    st.subheader("未录取学生 / 手动指派")
    un = db.unmatched()
    if not un:
        st.success("所有学生都已分配。")
    else:
        uteach = pd.DataFrame([{"学号": s["sid"], "姓名": s["name"],
                                "类别": "MBA" if s["type"] == "MBA" else "普通硕士",
                                "方向": "金融" if s["direction"] == "finance" else "保险"}
                               for s in un])
        st.dataframe(uteach, use_container_width=True, hide_index=True)
        _sopts = ["%s %s" % (s["sid"], s["name"]) for s in un]
        sid = st.selectbox("选择学生", _sopts, key="assign_stu")
        _srow = [s for s in un if s["sid"] == sid.split()[0]][0]
        free = [b for b in db.teacher_board(_srow)
                if b["_eligible"] and b["剩余"] > 0]
        _aopts = ["%s %s（剩余%d）" % (b["工号"], b["导师"], b["剩余"])
                  for b in free] if free else ["（没有空位）"]
        _al2t = {o: b["tid"] for o, b in zip(_aopts, free)}
        with st.form("assign"):
            c1, c2 = st.columns(2)
            c1.write("**学生**：%s" % sid)
            tid = c2.selectbox("指派给", _aopts, key="assign_tid")
            if st.form_submit_button("指派", type="primary") and free:
                ok, msg = db.admin_assign(sid.split()[0], _al2t[tid])
                (st.success if ok else st.error)(msg)
                if ok:
                    st.rerun()

    st.divider()
    st.subheader("更换学生导师")
    _chg_q = st.text_input("查学生（学号或姓名）", key="chg_q")
    if _chg_q.strip():
        _q = _chg_q.strip()
        _con = db.connect()
        try:
            _chg_rows = _con.execute(
                "SELECT s.*, p.tid AS ptid, t.name AS tname FROM students s "
                "JOIN picks p ON p.sid=s.sid JOIN teachers t ON t.tid=p.tid "
                "WHERE s.sid LIKE ? OR s.name LIKE ? ORDER BY s.sid LIMIT 30",
                ("%" + _q + "%", "%" + _q + "%")).fetchall()
        finally:
            _con.close()
        if not _chg_rows:
            st.info("没找到已分配导师的学生")
        else:
            _chg_labels = ["%s %s（%s ｜ 现导师：%s）" % (
                r["sid"], r["name"], "MBA" if r["type"] == "MBA" else "普硕", r["tname"])
                for r in _chg_rows]
            _chg_sel = st.selectbox("学生", _chg_labels, key="chg_stu")
            _chg_s = _chg_rows[_chg_labels.index(_chg_sel)]
            _chg_cands = [b for b in db.teacher_board(_chg_s)
                          if b["_eligible"] and b["剩余"] > 0 and b["tid"] != _chg_s["ptid"]]
            if not _chg_cands:
                st.info("没有可换的导师（其他导师都满了，或不符合条件）")
            else:
                _chg_opts = ["%s %s（剩余%d）" % (b["工号"], b["导师"], b["剩余"])
                             for b in _chg_cands]
                _chg_map = {o: b["tid"] for o, b in zip(_chg_opts, _chg_cands)}
                with st.form("change_teacher"):
                    _chg_new = st.selectbox("换成", _chg_opts, key="chg_new")
                    if st.form_submit_button("确认更换导师", type="primary"):
                        _ok, _msg = db.change_student_teacher(_chg_s["sid"], _chg_map[_chg_new])
                        (st.success if _ok else st.error)(_msg)
                        if _ok:
                            st.rerun()

    st.divider()
    st.subheader("导师确认情况")
    _cb = db.confirm_board()
    _done = sum(1 for x in _cb if x["confirmed"] == "是")
    st.caption("已确认 %d 位 / 共 %d 位导师" % (_done, len(_cb)))
    st.dataframe(pd.DataFrame([{
        "工号": x["staff_id"] or x["tid"], "导师": x["name"], "职称": x["title"],
        "名单": x["pool"], "已带": x["n"], "是否确认": x["confirmed"],
        "确认时间": x["confirm_ts"] or "—", "确认时人数": x["confirm_n"] if x["confirm_n"] is not None else "—",
    } for x in _cb]), use_container_width=True, hide_index=True, height=260)
    st.download_button(
        "下载导师确认表 CSV",
        pd.DataFrame([{
            "工号": x["staff_id"] or x["tid"], "导师": x["name"], "职称": x["title"],
            "名单": x["pool"], "名额上限": x["quota_max"], "已带学生数": x["n"],
            "是否确认": x["confirmed"], "确认时间": x["confirm_ts"] or "",
            "确认时人数": x["confirm_n"] if x["confirm_n"] is not None else "",
        } for x in _cb]).to_csv(index=False).encode("utf-8-sig"),
        file_name="导师确认表.csv", mime="text/csv", key="dl_confirm")

    st.divider()
    st.subheader("导入名单")
    with st.expander("学生表（粘贴 Excel 单元格）"):
        st.caption("必需列：学号 / 姓名 / 类别 / 方向。可选列（有就填，学生端不显示、导师端显示）："
                   "本科院校 / 本科专业 / GPA / 英语 / 科研实习 / 获奖 / 手机 / 邮箱 / 个人陈述")
        txt = st.text_area("学生数据", height=160, key="imp_s")
        if st.button("导入学生"):
            df = parse_tsv(txt)
            if df.empty:
                st.error("没解析到内容")
            else:
                def col(r, *names):
                    for n in names:
                        if n in df.columns and str(r.get(n, "")).strip() not in ("", "nan", "None"):
                            return str(r.get(n)).strip()
                    return None
                rows = [{"sid": str(r["学号"]).strip(), "name": str(r["姓名"]).strip(),
                         "type": r.get("类别", "NM"), "direction": r.get("方向", "金融"),
                         "school": col(r, "本科院校"), "major": col(r, "本科专业"),
                         "gpa": col(r, "GPA"), "english": col(r, "英语"),
                         "experience": col(r, "科研实习", "科研/实习"), "award": col(r, "获奖"),
                         "phone": col(r, "手机", "电话"), "email": col(r, "邮箱"),
                         "statement": col(r, "个人陈述", "研究意向")}
                        for _, r in df.iterrows()]
                st.success("导入/更新 %d 名学生" % db.upsert_students(rows))
    with st.expander("导师表（粘贴 Excel 单元格）"):
        st.caption("必需列：工号 / 姓名 / 职称 / 方向 / 可带MBA / 上限 / 下限 / MBA上限。"
                   "可选：简介 / 研究方向 / 招生要求 / 办公室 / 邮箱 / 主页")
        txt2 = st.text_area("导师数据", height=160, key="imp_t")
        if st.button("导入导师"):
            df = parse_tsv(txt2)
            if df.empty:
                st.error("没解析到内容")
            else:
                rows = []
                for _, r in df.iterrows():
                    rows.append({
                        "tid": str(r["工号"]).strip(), "name": str(r["姓名"]).strip(),
                        "title": str(r.get("职称", "副教授")).strip(),
                        "directions": str(r.get("方向", "金融")).replace("金融", "finance")
                                     .replace("保险", "insurance").replace("，", ";").replace("、", ";"),
                        "can_mba": 1 if str(r.get("可带MBA", "N")).strip().lower() in
                                        ("y", "yes", "1", "是", "可") else 0,
                        "quota_max": int(r.get("上限", 6) or 6),
                        "quota_min": int(r.get("下限", 2) or 2),
                        "mba_max": int(r.get("MBA上限", 3) or 3),
                        "intro": str(r.get("简介", "") or ""),
                        "research": str(r.get("研究方向", "") or ""),
                        "requirement": str(r.get("招生要求", "") or ""),
                        "office": str(r.get("办公室", "") or ""),
                        "email": str(r.get("邮箱", "") or ""),
                        "homepage": str(r.get("主页", "") or ""),
                    })
                st.success("导入/更新 %d 位导师" % db.upsert_teachers(rows))

    st.divider()
    st.subheader("导出结果")
    res = pd.DataFrame(db.result_table())
    if not res.empty:
        res = res.rename(columns={"sid": "学号", "name": "姓名", "type": "类别",
                                  "direction": "方向", "tid": "导师工号",
                                  "tname": "导师", "rank": "志愿序"})
        st.dataframe(res, use_container_width=True, hide_index=True, height=300)
        st.download_button("下载分配结果 CSV", to_csv(res), "results.csv", "text/csv", type="primary")
    st.download_button("下载导师汇总 CSV", to_csv(board), "teacher_summary.csv", "text/csv")

    st.divider()
    with st.expander("演示数据"):
        st.caption("会清空当前学生 / 志愿 / 录取记录，只保留导师与学生的演示名单。")
        if st.button("生成演示数据（12 导师 + 65 学生）"):
            st.success(db.seed_demo())
            st.rerun()
