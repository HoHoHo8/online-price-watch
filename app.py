import glob
import os
import re
import json
import streamlit as st
import pandas as pd
import numpy as np
import plotly.express as px
from datetime import datetime, timedelta

# ---------------------------------------------------------
# 1. 頁面與 UI 基礎設定 (適應手機與桌面端)
# ---------------------------------------------------------
st.set_page_config(
    page_title="香港網上超市價格與優惠追蹤系統",
    layout="wide",
    initial_sidebar_state="expanded"
)

# 手機端 UI 微調 CSS
st.markdown("""
    <style>
    .stMetric {
        background-color: #f8f9fa;
        padding: 10px;
        border-radius: 8px;
        box-shadow: 0 1px 3px rgba(0,0,0,0.1);
    }
    @media (max-width: 768px) {
        .block-container {
            padding-left: 0.5rem;
            padding-right: 0.5rem;
        }
    }
    </style>
""", unsafe_allow_html=True)

# ---------------------------------------------------------
# 🔒 密碼登入機制設定
# ---------------------------------------------------------
APP_PASSWORD = "zakuissmart_168"

if "authenticated" not in st.session_state:
    st.session_state.authenticated = False

def login_page():
    st.title("🔒 超市價格追蹤系統 - 身份驗證")
    st.markdown("本系統僅供內部/個人研究使用，請輸入存取密碼。")
    
    password_input = st.text_input("請輸入密碼", type="password")
    if st.button("登入"):
        if password_input == APP_PASSWORD:
            st.session_state.authenticated = True
            st.success("密碼正確！正在進入系統...")
            st.rerun()
        else:
            st.error("❌ 密碼不正確，請重新輸入。")

if not st.session_state.authenticated:
    login_page()
    st.stop()

# ---------------------------------------------------------
# 🔓 通過驗證後的 Dashboard 主體
# ---------------------------------------------------------

st.sidebar.title("👤 使用者權限")
if st.sidebar.button("🚪 安全登出"):
    st.session_state.authenticated = False
    st.rerun()

if st.sidebar.button("🔄 強制刷新最新數據"):
    st.cache_data.clear()
    st.success("快取已清除！正在讀取最新數據...")
    st.rerun()

st.sidebar.markdown("---")
st.title("🛒 香港網上超市價格追蹤 & 智能決策系統")

# ---------------------------------------------------------
# 🧮 核心引擎 1：多件優惠折算 (Effective Price) + 單位價格標準化
# ---------------------------------------------------------
def compute_effective_price(row):
    """
    解析 offers 欄位的多件促銷（例如：買2件$70、買一送一、第2件半價），計算折後實質單價
    """
    price = row['price']
    offer = str(row.get('offers', ''))
    if pd.isna(price) or price <= 0:
        return price
    if not offer or offer in ['—', 'nan', 'None']:
        return price

    # 1. 買一送一 / 買1送1
    if re.search(r'買[一1]送[一1]', offer):
        return round(price / 2.0, 2)

    # 2. 第2件半價 / 第二件半價
    if re.search(r'第[二2]件半價', offer):
        return round((price * 1.5) / 2.0, 2)

    # 3. 買 N 件 $X (例如: 買2件$50, 買3件 $100, 2件$39.9)
    m_multi = re.search(r'(?:買\s*)?(\d+)\s*(?:件|罐|包|支|盒|排|樽)\s*[\$＄]\s*(\d+(?:\.\d+)?)', offer)
    if m_multi:
        qty = int(m_multi.group(1))
        total_p = float(m_multi.group(2))
        if qty > 0 and total_p > 0:
            eff = total_p / qty
            if eff <= price:
                return round(eff, 2)

    # 4. N折優惠 (例如: 8折, 85折, 75折)
    m_disc = re.search(r'(\d{1,2})\s*折', offer)
    if m_disc:
        disc_str = m_disc.group(1)
        rate = float(disc_str) / 10.0 if len(disc_str) == 1 else float(disc_str) / 100.0
        if 0 < rate < 1:
            return round(price * rate, 2)

    return price

def parse_unit_price_details(row):
    """
    從商品名稱提取重量/容量/件數，並以「折後實質單價」計算標準單價字串與純數值（方便排序）
    """
    name = str(row['item_name'])
    price = row.get('effective_price', row['price'])
    
    if pd.isna(price) or price <= 0:
        return ("N/A", np.nan, "其他")
        
    match_weight = re.search(r'(\d+(?:\.\d+)?)\s*(千克|公斤|kg|克|g)', name, re.IGNORECASE)
    if match_weight:
        val, unit = float(match_weight.group(1)), match_weight.group(2).lower()
        if unit in ['kg', '千克', '公斤']:
            val *= 1000
        if val > 0:
            p_100g = (price / val) * 100
            return (f"${p_100g:.2f}/100g", round(p_100g, 4), "$/100g")

    match_vol = re.search(r'(\d+(?:\.\d+)?)\s*(毫升|ml|l|升)', name, re.IGNORECASE)
    if match_vol:
        val, unit = float(match_vol.group(1)), match_vol.group(2).lower()
        if unit in ['l', '升']:
            val *= 1000
        if val > 0:
            p_100ml = (price / val) * 100
            return (f"${p_100ml:.2f}/100ml", round(p_100ml, 4), "$/100ml")

    match_count = re.search(r'(\d+)\s*(包|個|罐|支|件|個裝|包裝|盒|卷|卷裝)', name)
    if match_count:
        val = float(match_count.group(1))
        if val > 0:
            p_unit = price / val
            return (f"${p_unit:.2f}/件", round(p_unit, 4), "$/件")

    return ("—", np.nan, "其他")

# ---------------------------------------------------------
# 🔮 核心引擎 2：促銷週期預測器 (Promo Cycle Predictor)
# ---------------------------------------------------------
def analyze_promo_cycles(shop_df):
    """
    分析單一貨品在單一超市的歷史價格波段，推算平均促銷間隔天數與下次預計特價時間
    """
    s_df = shop_df.sort_values('date').drop_duplicates(subset=['date']).copy()
    if len(s_df) < 5:
        return None, pd.DataFrame()

    prices = s_df['effective_price'].values
    max_p = np.max(prices)
    min_p = np.min(prices)
    median_p = np.median(prices)

    # 若歷史價格從未波動（一直維持同價），則無促銷週期
    if max_p <= min_p * 1.02:
        return {
            "status": "無波動",
            "summary": "價格長期固定，無明顯減價週期",
            "avg_cycle": None,
            "days_since_last": None,
            "est_days_left": None,
            "promo_price_avg": min_p,
            "regular_price_avg": max_p,
            "confidence": "無"
        }, pd.DataFrame()

    # 定義特價門檻：低於歷史中位數 96% 或接近歷史低位（Q25 與中位數之間）
    q25_p = np.percentile(prices, 25)
    promo_threshold = min(median_p * 0.96, max(q25_p * 1.02, min_p * 1.05))
    if promo_threshold >= max_p:
        promo_threshold = (max_p + min_p) / 2.0

    s_df['is_promo'] = s_df['effective_price'] <= promo_threshold

    # 將連續的特價日合併為「單次促銷波段 (Promo Event)」
    s_df['block_id'] = (s_df['is_promo'] != s_df['is_promo'].shift()).cumsum()
    promo_blocks = s_df[s_df['is_promo']].groupby('block_id').agg(
        開始日期=('date', 'min'),
        結束日期=('date', 'max'),
        持續天數=('date', 'count'),
        波段最低價=('effective_price', 'min'),
        波段均價=('effective_price', 'mean'),
        促銷標籤=('offers', lambda x: ', '.join([v for v in x.unique() if v != '—']) or '直接減價')
    ).reset_index(drop=True)

    if promo_blocks.empty:
        return None, pd.DataFrame()

    promo_blocks['距上次特價間隔(天)'] = promo_blocks['開始日期'].diff().dt.days
    latest_date = s_df['date'].max()
    is_currently_promo = bool(s_df.iloc[-1]['is_promo'])
    last_promo_start = promo_blocks.iloc[-1]['開始日期']
    last_promo_end = promo_blocks.iloc[-1]['結束日期']
    days_since_start = (latest_date - last_promo_start).days
    days_since_end = (latest_date - last_promo_end).days

    intervals = promo_blocks['距上次特價間隔(天)'].dropna()
    promo_avg_p = promo_blocks['波段最低價'].mean()
    reg_avg_p = s_df[~s_df['is_promo']]['effective_price'].mean() if (~s_df['is_promo']).any() else max_p

    if len(intervals) == 0:
        # 歷史上只出現過 1 次促銷
        return {
            "status": "單次紀錄",
            "summary": f"歷史僅見 1 次特價（{last_promo_start.strftime('%m/%d')}，低見 ${promo_avg_p:.2f}），數據累積中",
            "avg_cycle": None,
            "days_since_last": days_since_end,
            "est_days_left": None,
            "promo_price_avg": promo_avg_p,
            "regular_price_avg": reg_avg_p,
            "confidence": "低 (僅1次)"
        }, promo_blocks

    avg_cycle = float(intervals.mean())
    std_cycle = float(intervals.std()) if len(intervals) >= 2 else 0.0

    # 評估規律穩定度
    if len(intervals) >= 3 and std_cycle <= avg_cycle * 0.25:
        confidence = "🟢 高 (規律極穩)"
    elif len(intervals) >= 2 and std_cycle <= avg_cycle * 0.45:
        confidence = "🟡 中 (具週期性)"
    else:
        confidence = "⚪ 浮動 (不定期促銷)"

    est_next_date = last_promo_start + timedelta(days=round(avg_cycle))
    est_days_left = (est_next_date - latest_date).days

    if is_currently_promo:
        advice = f"🔥 **正處於特價窗口！**（平均特價均價 ${promo_avg_p:.2f}，建議趁低吸納）"
    elif est_days_left <= 3:
        advice = f"⏳ **極接近下次減價期！**（預計約 {max(0, est_days_left)} 天內減價，強烈建議忍手等特價）"
    elif est_days_left <= 7:
        advice = f"👀 **距預計特價約 {est_days_left} 天**（非急用可多等一週）"
    else:
        advice = f"📅 **處於正價期**（預計約 {est_days_left} 天後／{est_next_date.strftime('%Y-%m-%d')} 附近再現特價）"

    return {
        "status": "已建立週期模型",
        "summary": advice,
        "avg_cycle": round(avg_cycle, 1),
        "days_since_last": days_since_end,
        "est_days_left": est_days_left,
        "est_next_date": est_next_date.strftime('%Y-%m-%d'),
        "promo_price_avg": promo_avg_p,
        "regular_price_avg": reg_avg_p,
        "confidence": confidence
    }, promo_blocks

# ---------------------------------------------------------
# 📊 讀取歷史資料 (Parquet 高效能快取 + 日期/超市/優惠標準化)
# ---------------------------------------------------------
def fix_inverted_date(date_str):
    if pd.isna(date_str):
        return date_str
    
    s = str(date_str).strip()
    match = re.match(r'^(\d{4})-(\d{2})-(\d{2})', s)
    if match:
        year, month, day = match.groups()
        if year == '2026' and day == '08' and int(month) < 8:
            return f"2026-08-{month.zfill(2)}"
        return f"{year}-{month}-{day}"
    
    match_slash = re.match(r'^(\d{1,2})/(\d{1,2})/(\d{4})', s)
    if match_slash:
        day, month, year = match_slash.groups()
        if year == '2026' and day == '08' and int(month) < 8:
            return f"2026-08-{month.zfill(2)}"
        return f"{year}-{month.zfill(2)}-{day.zfill(2)}"
        
    return s

@st.cache_data(ttl=3600)
def load_data():
    parquet_cache_path = 'data/cache_data_v2.parquet'
    csv_files = glob.glob('data/*.csv')
    
    use_parquet = False
    if os.path.exists(parquet_cache_path) and csv_files:
        parquet_mtime = os.path.getmtime(parquet_cache_path)
        latest_csv_mtime = max([os.path.getmtime(f) for f in csv_files])
        if parquet_mtime > latest_csv_mtime:
            use_parquet = True

    if use_parquet:
        df = pd.read_parquet(parquet_cache_path)
    else:
        if not csv_files:
            raise FileNotFoundError("未在 data/ 資料夾中找到任何 CSV 數據檔案！")
            
        df_list = []
        for f in csv_files:
            try:
                temp_df = pd.read_csv(f)
                if not temp_df.empty:
                    df_list.append(temp_df)
            except pd.errors.EmptyDataError:
                continue

        if not df_list:
            raise FileNotFoundError("data/ 資料夾內的 CSV 檔案皆無有效數據！")
            
        df = pd.concat(df_list, ignore_index=True)
        
        df['date'] = df['date'].apply(fix_inverted_date)
        df['date'] = pd.to_datetime(df['date'], errors='coerce')
        
        supermarket_mapping = {
            'MARKET PLACE / JASONS': 'Market Place / Jasons',
            'MARKET PLACE BY JASONS': 'Market Place / Jasons',
            'Market Place / JASONS': 'Market Place / Jasons',
            'Market Place by Jasons': 'Market Place / Jasons',
            'Market Place/Jasons': 'Market Place / Jasons'
        }
        
        df['supermarket'] = df['supermarket'].fillna('其他超市').astype(str).str.strip()
        df['supermarket'] = df['supermarket'].replace(supermarket_mapping)
        
        if 'cat1' not in df.columns:
            df['cat1'] = '一般主類別'
        if 'category' not in df.columns:
            df['category'] = df['cat1']
        if 'offers' not in df.columns:
            df['offers'] = '—'
            
        df['cat1'] = df['cat1'].fillna('未分類主類別')
        df['category'] = df['category'].fillna('未分類子類別')
        df['brand'] = df['brand'].fillna('其他品牌')
        df['item_name'] = df['item_name'].fillna('未命名貨品')
        df['offers'] = df['offers'].fillna('—').astype(str).str.strip().replace({'': '—', 'nan': '—', 'None': '—'})
        df['price'] = pd.to_numeric(df['price'], errors='coerce')
        df = df.dropna(subset=['price', 'date'])
        
        df['effective_price'] = df.apply(compute_effective_price, axis=1)
        parsed_res = df.apply(parse_unit_price_details, axis=1)
        df['unit_price_str'] = [r[0] for r in parsed_res]
        df['unit_price_num'] = [r[1] for r in parsed_res]
        df['unit_type'] = [r[2] for r in parsed_res]

        try:
            df.to_parquet(parquet_cache_path, index=False)
        except Exception:
            pass
            
    return df

try:
    df_full = load_data()
    min_db_date = df_full['date'].min().date()
    max_db_date = df_full['date'].max().date()
    system_latest_date = max_db_date.strftime('%Y-%m-%d')
except Exception as e:
    st.error(f"未搵到歷史數據或格式有誤，請檢查 data/ 資料夾！錯誤訊息: {e}")
    st.stop()

# ---------------------------------------------------------
# 📌 個人常買觀察清單 (Watchlist) 持久化管理
# ---------------------------------------------------------
WATCHLIST_FILE = 'data/watchlist.json'

def load_watchlist():
    if os.path.exists(WATCHLIST_FILE):
        try:
            with open(WATCHLIST_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_watchlist(wl):
    try:
        os.makedirs('data', exist_ok=True)
        with open(WATCHLIST_FILE, 'w', encoding='utf-8') as f:
            json.dump(wl, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

if "watchlist" not in st.session_state:
    st.session_state.watchlist = load_watchlist()

# ---------------------------------------------------------
# 📅 全局日期區間選擇器
# ---------------------------------------------------------
st.sidebar.header("📅 觀察時間區間 (Period)")
period_preset = st.sidebar.selectbox(
    "快捷時間範圍：",
    options=["全部歷史數據", "最近 7 天", "最近 14 天", "最近 30 天", "最近 90 天", "自訂日期範圍"],
    index=0
)

if period_preset == "最近 7 天":
    start_date = max(min_db_date, max_db_date - timedelta(days=7))
    end_date = max_db_date
elif period_preset == "最近 14 天":
    start_date = max(min_db_date, max_db_date - timedelta(days=14))
    end_date = max_db_date
elif period_preset == "最近 30 天":
    start_date = max(min_db_date, max_db_date - timedelta(days=30))
    end_date = max_db_date
elif period_preset == "最近 90 天":
    start_date = max(min_db_date, max_db_date - timedelta(days=90))
    end_date = max_db_date
elif period_preset == "自訂日期範圍":
    date_range = st.sidebar.date_input(
        "選擇開始及結束日期：",
        value=(max(min_db_date, max_db_date - timedelta(days=30)), max_db_date),
        min_value=min_db_date,
        max_value=max_db_date
    )
    if isinstance(date_range, tuple) and len(date_range) == 2:
        start_date, end_date = date_range
    else:
        start_date = date_range[0] if isinstance(date_range, tuple) else date_range
        end_date = max_db_date
else:
    start_date = min_db_date
    end_date = max_db_date

df = df_full[(df_full['date'].dt.date >= start_date) & (df_full['date'].dt.date <= end_date)].copy()

st.caption(
    f"🌐 數據庫最新更新：**{system_latest_date}** ｜ "
    f"📅 當前分析區間：**{start_date.strftime('%Y-%m-%d')}** 至 **{end_date.strftime('%Y-%m-%d')}** "
    f"(共 {(end_date - start_date).days + 1} 天)"
)
st.sidebar.markdown("---")

if df.empty:
    st.warning("⚠️ 所選日期區間內沒有任何價格數據，請調整左側日期範圍！")
    st.stop()

# ---------------------------------------------------------
# 定義選單名稱常量
# ---------------------------------------------------------
MENU_SINGLE_ITEM = "🔍 單一貨品深度追蹤 & 促銷週期預測"
MENU_WATCHLIST = "⭐ 我的常買觀察清單 (Watchlist)"
MENU_DEAL_FINDER = "🔥 著數與降價掃瞄器 (Deal Finder)"
MENU_BASKET_CALC = "🛒 購物籃總價比價神器 (Basket Calculator)"
MENU_CAT_COMPARE = "⚖️ 同類別標準單價比拼 (Unit Price Rank)"
MENU_CAT_OVERVIEW = "🌐 全庫同籃通脹與勝率大盤 (Same-Basket CPI)"
MENU_BENCHMARK = "⚔️ 消委會對標 Benchmark"
MENU_MACRO_INSIGHTS = "📈 單一品類價格變動與通脹分析 (Macro)"

page = st.sidebar.radio("📌 請選擇分析功能", [
    MENU_SINGLE_ITEM,
    MENU_WATCHLIST,
    MENU_DEAL_FINDER,
    MENU_BASKET_CALC,
    MENU_CAT_COMPARE,
    MENU_CAT_OVERVIEW,
    MENU_BENCHMARK,
    MENU_MACRO_INSIGHTS
])
st.sidebar.markdown("---")


# ==========================================
# 🔍 頁面 1：單一貨品深度追蹤 & 促銷週期預測 (Promo Cycle Predictor)
# ==========================================
if page == MENU_SINGLE_ITEM:
    st.sidebar.header("🔍 篩選條件")
    
    search_keyword = st.sidebar.text_input("🔍 關鍵字快速搜尋貨品名稱", "")
    categories = sorted(df['category'].dropna().unique().tolist())
    selected_cat = st.sidebar.selectbox("1. 選擇貨品類別", options=["全部類別"] + categories)

    df_filtered = df if selected_cat == "全部類別" else df[df['category'] == selected_cat]

    if search_keyword:
        df_filtered = df_filtered[df_filtered['item_name'].str.contains(search_keyword, case=False, na=False)]

    brands = sorted(df_filtered['brand'].
