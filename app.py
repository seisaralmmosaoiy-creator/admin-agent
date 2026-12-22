import os
import io
import re
import time
import base64
import sqlite3
import datetime
import requests
import streamlit as st
import pandas as pd
import plotly.express as px
from google import genai
from google.genai import types
from PIL import Image
from pypdf import PdfReader
import docx

st.set_page_config(
    page_title="الوكيل التنفيذي وإدارة عطاء المرجعية",
    layout="wide",
    page_icon="⚡",
)

# ==========================================
# 1. التنظيف والتهيئة الأساسية
# ==========================================
DB_FILE = "archive.db"
DEFAULT_SITE_URL = "https://ataamarjaia.com"

def clean_text_output(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"\b\d{1,2}:\d{2}\b", "", text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()

def markdown_to_wp_html(text: str) -> str:
    lines = (text or "").splitlines()
    html_parts = []
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line.startswith("### "):
            html_parts.append(f"<h3>{re.sub(r'\*\*(.*?)\*\*', r'<strong>\1</strong>', line[4:])}</h3>")
        elif line.startswith("## "):
            html_parts.append(f"<h2>{re.sub(r'\*\*(.*?)\*\*', r'<strong>\1</strong>', line[3:])}</h2>")
        elif line.startswith("# "):
            html_parts.append(f"<h1>{re.sub(r'\*\*(.*?)\*\*', r'<strong>\1</strong>', line[2:])}</h1>")
        else:
            formatted = re.sub(r"\*\*(.*?)\*\*", r"<strong>\1</strong>", line)
            html_parts.append(f"<p>{formatted}</p>")
    return "\n".join(html_parts)

@st.cache_resource
def get_db_connection():
    conn = sqlite3.connect(DB_FILE, check_same_thread=False)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            category TEXT,
            title TEXT,
            prompt TEXT,
            response TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_records_cat ON records(category)")
    conn.commit()
    return conn

conn_db = get_db_connection()

def save_record(category: str, title: str, prompt: str, response: str):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with conn_db:
        conn_db.execute(
            "INSERT INTO records (timestamp, category, title, prompt, response) VALUES (?, ?, ?, ?, ?)",
            (ts, category, title[:120], prompt[:4000], response),
        )

def get_records(search_query: str = "", category_filter: str = "الكل", limit: int = 100):
    sql = "SELECT id, timestamp, category, title, prompt, response FROM records WHERE 1=1"
    params = []
    if category_filter != "الكل":
        sql += " AND category = ?"
        params.append(category_filter)
    if search_query.strip():
        sql += " AND (title LIKE ? OR prompt LIKE ? OR response LIKE ?)"
        s = f"%{search_query.strip()}%"
        params.extend([s, s, s])
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    return conn_db.execute(sql, params).fetchall()

def get_memory_context(max_items: int = 5) -> str:
    rows = conn_db.execute(
        "SELECT timestamp, category, title, response FROM records ORDER BY id DESC LIMIT ?",
        (max_items,),
    ).fetchall()
    if not rows:
        return ""
    lines = ["[ذاكرة تراكمية مختصرة لربط القضايا والقرارات]:"]
    for ts, cat, title, resp in reversed(rows):
        snippet = re.sub(r"\s+", " ", (resp or ""))[:260]
        lines.append(f"- ({ts}) [{cat}] {title}: {snippet}")
    return "\n".join(lines)

def delete_record(record_id: int):
    with conn_db:
        conn_db.execute("DELETE FROM records WHERE id = ?", (record_id,))

# ==========================================
# 2. إعداد Gemini Client مع كاش وسرعة
# ==========================================
api_key = st.secrets.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY")
if not api_key:
    st.error("⚠️ يرجى ضبط GEMINI_API_KEY في Secrets.")
    st.stop()

@st.cache_resource
def get_genai_client(key: str) -> genai.Client:
    return genai.Client(api_key=key.strip())

client = get_genai_client(api_key)

# ==========================================
# 3. أدوات الملفات و Word
# ==========================================
@st.cache_data(show_spinner=False)
def extract_text_cached(file_name: str, file_bytes: bytes) -> str:
    bio = io.BytesIO(file_bytes)
    if file_name.lower().endswith(".pdf"):
        reader = PdfReader(bio)
        return "\n".join((p.extract_text() or "") for p in reader.pages)
    if file_name.lower().endswith(".docx"):
        doc = docx.Document(bio)
        return "\n".join(p.text for p in doc.paragraphs if p.text.strip())
    try:
        return file_bytes.decode("utf-8", errors="ignore")
    except Exception:
        return ""

def create_docx_download(content_text: str, title: str = "المستند") -> bytes:
    doc = docx.Document()
    doc.add_heading(title, level=0)
    for line in (content_text or "").split("\n"):
        if line.strip():
            doc.add_paragraph(line.strip())
    bio = io.BytesIO()
    doc.save(bio)
    return bio.getvalue()

def build_payload(system_instruction: str, user_text: str, uploaded_file, use_memory: bool = True):
    parts = []
    file_block = ""
    if uploaded_file is not None:
        raw = uploaded_file.getvalue()
        if uploaded_file.type and uploaded_file.type.startswith("image/"):
            parts.append(Image.open(io.BytesIO(raw)))
            file_block = f"\n[صورة مرفقة: {uploaded_file.name}]"
        else:
            extracted = extract_text_cached(uploaded_file.name, raw)
            file_block = f"\n[محتوى ملف ({uploaded_file.name})]:\n{extracted[:9000]}"

    memory_block = f"\n{get_memory_context(5)}\n" if use_memory else "\n"
    prompt = f"{system_instruction}{memory_block}{file_block}\n[الطلب]:\n{user_text}"
    parts.append(prompt)
    return parts

def run_ai(contents, model_name: str, temperature: float = 0.25, max_output_tokens: int = 2500) -> str:
    last_err = None
    cfg = types.GenerateContentConfig(
        temperature=temperature,
        max_output_tokens=max_output_tokens,
    )
    fallback_models = [model_name] + [
        m for m in ["gemini-3.5-flash-lite", "gemini-3.7-flash", "gemini-3.1-pro-preview"] if m != model_name
    ]
    for m_name in fallback_models:
        for attempt in range(2):
            try:
                res = client.models.generate_content(
                    model=m_name,
                    contents=contents,
                    config=cfg,
                )
                return clean_text_output(res.text or "")
            except Exception as e:
                last_err = e
                msg = str(e)
                if "404" in msg or "NOT_FOUND" in msg:
                    break
                if any(k in msg for k in ["429", "503", "UNAVAILABLE", "RESOURCE_EXHAUSTED"]):
                    time.sleep(1.5 * (attempt + 1))
                    continue
                break
    raise RuntimeError(f"تعذر التنفيذ ({model_name}): {last_err}")

# ==========================================
# 4. أدوات إدارة موقع عطاء المرجعية (WordPress)
# ==========================================
def get_wp_config():
    base_url = (st.secrets.get("WP_BASE_URL") or DEFAULT_SITE_URL).rstrip("/")
    username = (st.secrets.get("WP_USERNAME") or "").strip()
    app_password = re.sub(r"\s+", "", (st.secrets.get("WP_APP_PASSWORD") or ""))
    return base_url, username, app_password

def _wp_headers(username: str, app_password: str) -> dict:
    clean_user = (username or "").strip()
    clean_pass = re.sub(r"\s+", "", (app_password or ""))
    token = base64.b64encode(f"{clean_user}:{clean_pass}".encode("utf-8")).decode("ascii")
    return {
        "Authorization": f"Basic {token}",
        "Accept": "application/json",
    }

def check_site_health(base_url: str) -> dict:
    info = {"reachable": False, "status": None, "wp_api": False, "title": "", "error": ""}
    try:
        r = requests.get(base_url, timeout=8, headers={"User-Agent": "AtaMarjaiaAgent/1.0"})
        info["status"] = r.status_code
        info["reachable"] = r.ok
        m = re.search(r"<title>(.*?)</title>", r.text, re.IGNORECASE | re.DOTALL)
        if m:
            info["title"] = re.sub(r"\s+", " ", m.group(1)).strip()
    except Exception as e:
        info["error"] = str(e)
    try:
        r_api = requests.get(f"{base_url.rstrip('/')}/wp-json", timeout=6)
        info["wp_api"] = r_api.status_code == 200
    except Exception:
        pass
    return info

def wp_create_post(base_url: str, username: str, app_password: str, title: str, html_body: str, status: str = "draft", excerpt: str = ""):
    url = f"{base_url.rstrip('/')}/wp-json/wp/v2/posts"
    payload = {
        "title": title,
        "content": html_body,
        "status": status,
        "excerpt": excerpt,
    }
    resp = requests.post(url, headers=_wp_headers(username, app_password), json=payload, timeout=15)
    resp.raise_for_status()
    return resp.json()

def wp_list_recent_posts(base_url: str, username: str, app_password: str, per_page: int = 5):
    url = f"{base_url.rstrip('/')}/wp-json/wp/v2/posts"
    params = {"per_page": per_page, "status": "any"}
    resp = requests.get(url, headers=_wp_headers(username, app_password), params=params, timeout=12)
    resp.raise_for_status()
    return resp.json()

# ==========================================
# 5. الشريط الجانبي والواجهة
# ==========================================
with st.sidebar:
    st.header("⚡ إعدادات الأداء والربط")
    model_choice = st.selectbox(
        "النموذج النشط:",
        ["gemini-3.5-flash-lite", "gemini-3.7-flash", "gemini-3.1-pro-preview"],
        index=0,
    )
    use_memory = st.checkbox("🧠 ربط الذاكرة التراكمية", value=True)
    strict_mode = st.checkbox("🎯 دقة عالية (حرارة منخفضة)", value=True)
    temp_val = 0.2 if strict_mode else 0.6

    st.markdown("---")
    wp_url, wp_user, wp_pass = get_wp_config()
    st.caption(f"🌐 الموقع: {wp_url}")
    st.caption("🔐 ربط WordPress: " + ("جاهز" if (wp_user and wp_pass) else "غير مضبوط (وضع التحرير فقط)"))

st.title("🏛️ الوكيل التنفيذي وإدارة عطاء المرجعية")

t_sec, t_site, t_res, t_press, t_docs, t_mgmt, t_arch = st.tabs([
    "⚡ السكرتير التنفيذي",
    "🌐 إدارة عطاء المرجعية",
    "📚 البحوث والتحقيق",
    "📰 الإعلام والصحافة",
    "📄 الوثائق والمقارنة",
    "🧭 التخطيط والتقويم",
    "🗄️ الأرشيف والبحث",
])

# --- تبويب السكرتير التنفيذي ---
with t_sec:
    st.subheader("السكرتير المباشر (صوت، ملفات، صور، نصوص)")
    c_a, c_b = st.columns(2)
    with c_a:
        audio_in = st.audio_input("🎙️ تسجيل صوتي:")
    with c_b:
        sec_file = st.file_uploader("📎 ملف أو صورة:", type=["pdf", "docx", "txt", "png", "jpg", "jpeg"], key="sec_f")
    sec_text = st.text_area("التوجيه أو الكتاب المطلوب:", height=110)

    if st.button("تنفيذ فوري", type="primary"):
        if audio_in or sec_file or sec_text.strip():
            with st.spinner("جاري التنفيذ..."):
                try:
                    sys_i = (
                        "أنت سكرتير تنفيذي دقيق وسريع. التزم بالقالب المطلوب حرفياً "
                        "(كتاب رسمي، مذكرة، قرار، أو تحليل). اربط بالذاكرة عند الحاجة، "
                        "ولا تضع أي طوابع زمنية صوتية."
                    )
                    parts = []
                    if audio_in:
                        parts.append(types.Part.from_bytes(data=audio_in.getvalue(), mime_type="audio/wav"))
                    parts.extend(build_payload(sys_i, sec_text or "نفذ المطلوب وفق المرفق.", sec_file, use_memory))
                    reply = run_ai(parts, model_choice, temperature=temp_val)
                    title = sec_text[:40] if sec_text.strip() else (sec_file.name if sec_file else "مهمة صوتية")
                    save_record("سكرتارية", title, sec_text, reply)
                    st.markdown(reply)
                    st.download_button("📥 تحميل Word", create_docx_download(reply, title), file_name="secretary.docx")
                except Exception as e:
                    st.error(str(e))
        else:
            st.warning("أدخل نصاً أو صوتاً أو ملفاً.")

# --- تبويب إدارة موقع عطاء المرجعية ---
with t_site:
    st.subheader("إدارة محتوى ونشر موقع عطاء المرجعية")
    wp_url, wp_user, wp_pass = get_wp_config()

    col_h1, col_h2 = st.columns([2, 1])
    with col_h1:
        target_url = st.text_input("رابط الموقع:", value=wp_url)
    with col_h2:
        if st.button("🩺 فحص حالة الموقع"):
            h = check_site_health(target_url)
            st.json(h)

    section_kind = st.selectbox(
        "نوع المحتوى للموقع:",
        ["خبر مؤسسي / نشاط فروع", "بيان أو توجيه مركزي", "مقال علمي / ثقافي", "إعلان فعالية أو مسابقة"],
    )
    site_title = st.text_input("عنوان مبدئي للمادة:")
    site_file = st.file_uploader("📎 إرفاق صور أو ملف الفعالية:", type=["pdf", "docx", "txt", "png", "jpg", "jpeg"], key="site_f")
    site_notes = st.text_area("الوقائع، الفروع المشاركة، التواريخ، أو النقاط الأساسية:", height=120)
    publish_status = st.radio(
        "حالة النشر عند الإرسال لـ WordPress:",
        ["draft (مسودة للمراجعة)", "publish (نشر مباشر)"],
        index=0,
        horizontal=True,
    )
    wp_status = "publish" if publish_status.startswith("publish") else "draft"

    if st.button("✍️ توليد حزمة النشر (SEO + نص + وسوم)", type="primary"):
        if site_title.strip() or site_notes.strip() or site_file:
            with st.spinner("جاري تجهيز المادة للنشر..."):
                try:
                    sys_i = (
                        f"أنت مدير تحرير موقع عطاء المرجعية ({target_url}). "
                        f"القسم: {section_kind}. أخرج:\n"
                        "1) 3 عناوين SEO عربية فصيحة.\n"
                        "2) وصف ميتا (Meta Description) أقل من 160 حرفاً.\n"
                        "3) النص الكامل منسقاً بفقرات وعناوين فرعية.\n"
                        "4) وسوم (Tags) ومقترح نص بديل (Alt Text) للصور.\n"
                        "5) ملخص قصير للنشر في الشبكات."
                    )
                    parts = build_payload(sys_i, f"العنوان: {site_title}\nالوقائع: {site_notes}", site_file, use_memory)
                    pack = run_ai(parts, model_choice, temperature=0.35)
                    st.session_state["ataa_draft_pack"] = pack
                    st.session_state["ataa_draft_title"] = (site_title or "مادة عطاء المرجعية").strip()
                    save_record("موقع عطاء المرجعية", st.session_state["ataa_draft_title"], site_notes, pack)
                except Exception as e:
                    st.error(str(e))
        else:
            st.warning("أدخل عنواناً أو وقائع أو مرفقاً.")

    if "ataa_draft_pack" in st.session_state:
        st.markdown("### 📝 معاينة وقابلية التعديل قبل الإرسال")
        final_title = st.text_input("عنوان المقال المرسل لـ WordPress:", value=st.session_state.get("ataa_draft_title", "مادة عطاء المرجعية"))
        edited_html = st.text_area("نص المادة (يمكنك تعديله قبل الإرسال):", value=st.session_state["ataa_draft_pack"], height=260)
        c_dl, c_wp = st.columns(2)
        with c_dl:
            st.download_button(
                "📥 تحميل حزمة النشر (Word)",
                create_docx_download(edited_html, final_title),
                file_name="ataa_post.docx",
            )
        with c_wp:
            if wp_user and wp_pass:
                if st.button("🚀 إرسال إلى WordPress"):
                    try:
                        wp_html = markdown_to_wp_html(edited_html)
                        created = wp_create_post(
                            target_url,
                            wp_user,
                            wp_pass,
                            final_title,
                            wp_html,
                            status=wp_status,
                        )
                        st.success(f"تم الإنشاء بنجاح (ID: {created.get('id')}) بحالة: {created.get('status')}")
                    except Exception as e:
                        st.error(f"فشل الإرسال لـ WordPress: {e}")
            else:
                st.info("أضف WP_USERNAME و WP_APP_PASSWORD في Secrets لتفعيل الإرسال المباشر.")

    if wp_user and wp_pass and st.button("📋 عرض آخر 5 مقالات من WordPress"):
        try:
            posts = wp_list_recent_posts(target_url, wp_user, wp_pass, 5)
            for p in posts:
                st.write(f"- [{p.get('status')}] {p.get('title', {}).get('rendered', '')} — {p.get('link', '')}")
        except Exception as e:
            st.error(f"تعذر جلب المقالات: {e}")

# --- البحوث ---
with t_res:
    st.subheader("البحوث والتحقيق العلمي")
    r_topic = st.text_input("موضوع البحث:")
    r_file = st.file_uploader("📎 مرفق علمي:", type=["pdf", "docx", "txt", "png", "jpg", "jpeg"], key="r_f")
    r_notes = st.text_area("المحاور أو الأدلة:", height=100)
    if st.button("تحقيق وصياغة البحث"):
        if r_topic.strip() or r_file or r_notes.strip():
            with st.spinner("جاري التحقيق..."):
                try:
                    sys_i = "باحث ومحقق دقيق: حرر محل النزاع، الأدلة، المناقشات، والمختار بإيجاز محكم."
                    parts = build_payload(sys_i, f"العنوان: {r_topic}\n{r_notes}", r_file, use_memory)
                    reply = run_ai(parts, model_choice, temperature=0.2)
                    save_record("بحوث", r_topic or "بحث علمي", r_notes, reply)
                    st.markdown(reply)
                    st.download_button("📥 تحميل Word", create_docx_download(reply, r_topic or "بحث"), file_name="research.docx")
                except Exception as e:
                    st.error(str(e))

# --- الإعلام ---
with t_press:
    st.subheader("التحرير والإعلام الصحفي")
    p_file = st.file_uploader("📎 مرفق إعلامي:", type=["pdf", "docx", "txt", "png", "jpg", "jpeg"], key="p_f")
    p_facts = st.text_area("الوقائع والأرقام:", height=100)
    if st.button("صياغة المادة الإعلامية"):
        if p_facts.strip() or p_file:
            with st.spinner("جاري التحرير..."):
                try:
                    sys_i = "رئيس تحرير: قدم 3 عناوين، متن خبر متماسك، وصيغة للنشر السريع."
                    parts = build_payload(sys_i, p_facts, p_file, use_memory)
                    reply = run_ai(parts, model_choice, temperature=0.4)
                    save_record("إعلام", p_facts[:40] or "خبر", p_facts, reply)
                    st.markdown(reply)
                    st.download_button("📥 تحميل Word", create_docx_download(reply, "خبر صحفي"), file_name="press.docx")
                except Exception as e:
                    st.error(str(e))

# --- الوثائق والمقارنة ---
with t_docs:
    st.subheader("فحص ومقارنة الوثائق")
    mode = st.radio("الوضع:", ["فحص وثيقة/صورة", "مقارنة وثيقتين"], horizontal=True)
    if mode == "فحص وثيقة/صورة":
        d_file = st.file_uploader("ملف أو صورة:", type=["pdf", "docx", "txt", "png", "jpg", "jpeg"], key="d_f")
        d_q = st.text_input("المطلوب استخراجه أو تدقيقه:")
        if st.button("بدء الفحص") and d_file:
            with st.spinner("جاري الفحص..."):
                try:
                    parts = build_payload("مدقق وثائق صارم: استخرج الحقائق، الثغرات، والتوصيات.", d_q or "دقق الوثيقة.", d_file, use_memory)
                    reply = run_ai(parts, model_choice, temperature=0.15)
                    save_record("تدقيق", d_file.name, d_q, reply)
                    st.markdown(reply)
                except Exception as e:
                    st.error(str(e))
    else:
        c1, c2 = st.columns(2)
        f1 = c1.file_uploader("النسخة 1:", type=["pdf", "docx", "txt"], key="cmp1")
        f2 = c2.file_uploader("النسخة 2:", type=["pdf", "docx", "txt"], key="cmp2")
        if st.button("مقارنة") and f1 and f2:
            with st.spinner("جاري المقارنة..."):
                try:
                    t1 = extract_text_cached(f1.name, f1.getvalue())[:5500]
                    t2 = extract_text_cached(f2.name, f2.getvalue())[:5500]
                    reply = run_ai([f"قارن واستخرج جدول الفروق والتعارضات:\n[1]\n{t1}\n\n[2]\n{t2}"], model_choice, temperature=0.15)
                    save_record("مقارنة", f"{f1.name} vs {f2.name}", "", reply)
                    st.markdown(reply)
                except Exception as e:
                    st.error(str(e))

# --- التخطيط والتقويم ---
with t_mgmt:
    st.subheader("التخطيط الاستراتيجي والتقويم")
    m_file = st.file_uploader("📎 تقرير أو خطة سابقة:", type=["pdf", "docx", "txt", "png", "jpg", "jpeg"], key="m_f")
    m_notes = st.text_area("الأهداف أو المخطط مقابل المنجز:", height=100)
    if st.button("تحليل وتقويم"):
        if m_notes.strip() or m_file:
            with st.spinner("جاري التحليل..."):
                try:
                    parts = build_payload("مستشار قيادة: قدم خطة تنفيذية، RACI، ومؤشرات SMART، وتشخيص الانحرافات.", m_notes, m_file, use_memory)
                    reply = run_ai(parts, model_choice, temperature=0.25)
                    save_record("تخطيط", m_notes[:40] or "خطة", m_notes, reply)
                    st.markdown(reply)
                except Exception as e:
                    st.error(str(e))

    df = st.data_editor(
        pd.DataFrame({
            "المسار": ["السكرتارية", "عطاء المرجعية", "البحوث", "المتابعة"],
            "المستهدف (%)": [100, 100, 100, 100],
            "المنجز (%)": [90, 85, 80, 88],
        }),
        num_rows="dynamic",
    )
    if not df.empty:
        fig = px.bar(df, x="المسار", y=["المنجز (%)", "المستهدف (%)"], barmode="group")
        st.plotly_chart(fig, use_container_width=True)

# --- الأرشيف ---
with t_arch:
    st.subheader("الأرشيف والبحث")
    q = st.text_input("بحث:")
    cat = st.selectbox("التصنيف:", ["الكل", "سكرتارية", "موقع عطاء المرجعية", "بحوث", "إعلام", "تدقيق", "مقارنة", "تخطيط"])
    rows = get_records(q, cat)
    st.caption(f"النتائج: {len(rows)}")
    for rid, ts, c_name, title, prompt, resp in rows:
        with st.expander(f"[{c_name}] {title} — {ts}"):
            st.markdown(f"**المدخلات:** {prompt}")
            st.markdown("---")
            st.markdown(resp)
            col_d, col_x = st.columns([3, 1])
            col_d.download_button("📥 Word", create_docx_download(resp, title), file_name=f"rec_{rid}.docx", key=f"dl_{rid}")
            if col_x.button("🗑️ حذف", key=f"del_{rid}"):
                delete_record(rid)
                st.rerun()
