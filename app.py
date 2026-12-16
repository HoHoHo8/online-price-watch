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

    brands = sorted(df_filtered['brand'].dropna().unique().tolist())
    selected_brands = st.sidebar.multiselect("2. 選擇品牌 (可多選)", options=brands, default=brands)

    if selected_brands:
        df_filtered = df_filtered[df_filtered['brand'].isin(selected_brands)]

    only_offers = st.sidebar.checkbox("🏷️ 僅顯示含有特別優惠/促銷的商品")
    if only_offers:
        df_filtered = df_filtered[df_filtered['offers'] != '—']

    items = sorted(df_filtered['item_name'].dropna().unique().tolist())

    if not items:
        st.warning("⚠️ 找不到符合篩選條件的貨品！請嘗試放寬側邊欄的選擇條件或日期範圍。")
    else:
        selected_item = st.sidebar.selectbox("3. 選擇貨品", options=items)
        item_df = df_filtered[df_filtered['item_name'] == selected_item]
        # 促銷週期預測使用完整歷史數據（df_full）以確保週期樣本最準確
        item_full_history = df_full[df_full['item_name'] == selected_item]

        def calculate_metrics_v2(data):
            if data.empty:
                return pd.DataFrame()
            latest_date = data['date'].max()
            
            latest_rows = []
            for shop in data['supermarket'].unique():
                shop_data = data[data['supermarket'] == shop].sort_values('date')
                if not shop_data.empty:
                    latest_rows.append(shop_data.iloc[-1])
            
            if not latest_rows:
                return pd.DataFrame()
                
            latest_all_shops = pd.DataFrame(latest_rows)
            min_current_market_price = latest_all_shops['effective_price'].min()
            
            metrics = []
            for shop in data['supermarket'].unique():
                shop_data = data[data['supermarket'] == shop].sort_values('date')
                if shop_data.empty:
                    continue
                latest_row = shop_data.iloc[-1]
                first_row = shop_data.iloc[0]
                
                curr_price = latest_row['price']
                eff_price = latest_row['effective_price']
                first_eff = first_row['effective_price']
                period_min = shop_data['effective_price'].min()
                period_max = shop_data['effective_price'].max()
                
                curr_offer = latest_row.get('offers', '—')
                unit_p = latest_row.get('unit_price_str', '—')

                period_change = ((eff_price - first_eff) / first_eff * 100) if first_eff > 0 else 0.0

                history_p = shop_data['effective_price'].tolist()
                q25 = np.percentile(history_p, 25) if len(history_p) >= 3 else min(history_p)
                
                if eff_price > min_current_market_price + 0.01:
                    signal = "🔴 偏貴 (其他超市更平)"
                elif eff_price <= min_current_market_price + 0.01 and eff_price <= q25:
                    signal = "🟢 建議入手 (區間低位)"
                else:
                    signal = "🟡 價格平穩"

                def get_past_price(days):
                    target_date = latest_date - timedelta(days=days)
                    past_data = shop_data[shop_data['date'] <= target_date]
                    return past_data.iloc[-1]['effective_price'] if not past_data.empty else None

                dod = ((eff_price - get_past_price(1)) / get_past_price(1) * 100) if get_past_price(1) else None
                wow = ((eff_price - get_past_price(7)) / get_past_price(7) * 100) if get_past_price(7) else None
                
                metrics.append({
                    '超市': shop,
                    '表面標價 ($)': f"${curr_price:.2f}",
                    '折後實質價 ($)': f"${eff_price:.2f}",
                    '標準單價': unit_p,
                    '買入建議': signal,
                    '區間最低 / 最高': f"${period_min:.2f} / ${period_max:.2f}",
                    '選定區間變動': f"{period_change:+.2f}%",
                    'DoD': f"{dod:+.2f}%" if dod is not None else "N/A",
                    'WoW': f"{wow:+.2f}%" if wow is not None else "N/A",
                    '特別優惠': curr_offer
                })
            return pd.DataFrame(metrics)

        if not item_df.empty:
            st.subheader(f"📌 {selected_item} - 區間價格表現與買入訊號")

            metrics_df = calculate_metrics_v2(item_df)
            if not metrics_df.empty:
                st.dataframe(metrics_df, use_container_width=True, hide_index=True)

            st.subheader(f"📈 實質價格走勢圖 ({start_date} 至 {end_date})")
            fig = px.line(
                item_df, x='date', y='effective_price', color='supermarket',
                title=f"{selected_item} 在各大超市的折後實質價格走勢",
                labels={'date': '日期', 'effective_price': '折後實質價格 (HKD)', 'supermarket': '超市'},
                markers=True
            )
            fig.update_layout(hovermode="x unified")
            st.plotly_chart(fig, use_container_width=True)

            # ---------------------------------------------------------
            # 🔮 促銷週期預測面板 (Promo Cycle Predictor)
            # ---------------------------------------------------------
            st.markdown("---")
            st.subheader("🔮 促銷週期預測器 (Promo Cycle Predictor)")
            st.markdown("自動分析全庫歷史低位波段，計算各超市的**平均減價間隔天數**，預測下一輪特價窗口，幫你決定「立即買」還是「忍手等特價」！")

            shops_available = sorted(item_full_history['supermarket'].unique().tolist())
            selected_cycle_shop = st.selectbox("選擇要分析促銷規律的超市：", options=shops_available)
            
            shop_hist = item_full_history[item_full_history['supermarket'] == selected_cycle_shop]
            cycle_res, promo_blocks = analyze_promo_cycles(shop_hist)

            if cycle_res is None:
                st.info("ℹ️ 該超市的歷史價格數據天數不足（少於 5 天），暫無法建立促銷週期模型。")
            elif cycle_res["status"] == "無波動":
                st.info(f"ℹ️ 【{selected_cycle_shop}】{cycle_res['summary']}（均價維持在 ${cycle_res['regular_price_avg']:.2f}）。")
            else:
                st.info(f"💡 **AI 買入時機建議（{selected_cycle_shop}）**：{cycle_res['summary']}")
                
                c_p1, c_p2, c_p3, c_p4 = st.columns(4)
                with c_p1:
                    cycle_str = f"每 {cycle_res['avg_cycle']} 天" if cycle_res['avg_cycle'] else "樣本累積中"
                    st.metric("🔄 平均促銷週期", cycle_str, cycle_res['confidence'])
                with c_p2:
                    since_str = f"{cycle_res['days_since_last']} 天前" if cycle_res['days_since_last'] is not None else "N/A"
                    st.metric("⏱️ 距上次特價結束", since_str)
                with c_p3:
                    if cycle_res['est_days_left'] is not None:
                        next_label = "已到特價期" if cycle_res['est_days_left'] <= 0 else f"約 {cycle_res['est_days_left']} 天後"
                        st.metric("🎯 預計下次減價", next_label, f"目標日: {cycle_res['est_next_date']}")
                    else:
                        st.metric("🎯 預計下次減價", "待第2次特價確認")
                with c_p4:
                    save_diff = cycle_res['regular_price_avg'] - cycle_res['promo_price_avg']
                    st.metric("💰 特價均價 vs 正價均價", f"${cycle_res['promo_price_avg']:.2f}", f"平時正價 ${cycle_res['regular_price_avg']:.2f} (省 ${save_diff:.2f})")

                if not promo_blocks.empty:
                    with st.expander(f"📋 查看【{selected_cycle_shop}】歷史特價波段明細 (共偵測到 {len(promo_blocks)} 次特價)"):
                        show_blocks = promo_blocks.copy()
                        show_blocks['開始日期'] = show_blocks['開始日期'].dt.strftime('%Y-%m-%d')
                        show_blocks['結束日期'] = show_blocks['結束日期'].dt.strftime('%Y-%m-%d')
                        st.dataframe(
                            show_blocks,
                            column_config={
                                "波段最低價": st.column_config.NumberColumn(format="$%.2f"),
                                "波段均價": st.column_config.NumberColumn(format="$%.2f"),
                            },
                            use_container_width=True, hide_index=True
                        )


# ==========================================
# ⭐ 頁面 2：我的常買觀察清單 (Watchlist & Target Price)
# ==========================================
elif page == MENU_WATCHLIST:
    st.subheader("⭐ 我的常買觀察清單與目標價警報")
    st.markdown("將你日常固定回購的商品加入觀察清單並設定「心水目標價」，系統會自動追蹤是否跌破目標價（包含多件優惠折算與促銷週期狀態）。")

    latest_date = df['date'].max()
    latest_df = df[df['date'] == latest_date].drop_duplicates(subset=['item_name', 'supermarket']).copy()
    all_items = sorted(df_full['item_name'].dropna().unique().tolist())

    with st.expander("➕ 新增 / 更新觀察貨品與目標價", expanded=len(st.session_state.watchlist) == 0):
        c_add1, c_add2, c_add3 = st.columns([3, 1, 1])
        with c_add1:
            search_wl = st.text_input("🔍 輸入關鍵字過濾貨品：", "", key="wl_search")
            wl_options = [i for i in all_items if search_wl.lower() in i.lower()] if search_wl else all_items
            selected_wl_item = st.selectbox("選擇要加入觀察的貨品：", options=wl_options if wl_options else ["無符合貨品"])
        with c_add2:
            cur_min = latest_df[latest_df['item_name'] == selected_wl_item]['effective_price'].min() if selected_wl_item in latest_df['item_name'].values else 50.0
            default_target = round(float(cur_min) * 0.95, 1) if pd.notna(cur_min) else 50.0
            target_price = st.number_input("設定目標價 (HKD)：", min_value=0.1, value=default_target, step=0.5)
        with c_add3:
            st.markdown("<br>", unsafe_allow_html=True)
            if st.button("💾 加入 / 更新清單", use_container_width=True):
                if selected_wl_item and selected_wl_item != "無符合貨品":
                    st.session_state.watchlist[selected_wl_item] = target_price
                    save_watchlist(st.session_state.watchlist)
                    st.success(f"已將【{selected_wl_item}】加入觀察清單 (目標價: ${target_price:.2f})")
                    st.rerun()

    if not st.session_state.watchlist:
        st.info("💡 目前觀察清單是空的，請點擊上方「新增 / 更新觀察貨品」加入你常買的日用品！")
    else:
        wl_rows = []
        hit_count = 0
        for item_name, t_price in st.session_state.watchlist.items():
            sub = latest_df[latest_df['item_name'] == item_name]
            if sub.empty:
                wl_rows.append({
                    '狀態': '⚪ 暫無今日數據',
                    '貨品名稱': item_name,
                    '心水目標價': t_price,
                    '目前最低有效價': np.nan,
                    '最平超市': '—',
                    '促銷週期提示': '—',
                    '標準單價': '—',
                    '特別優惠': '—'
                })
            else:
                best_row = sub.sort_values(by='effective_price', ascending=True).iloc[0]
                eff_p = best_row['effective_price']
                best_shop = best_row['supermarket']
                is_hit = eff_p <= t_price
                if is_hit:
                    hit_count += 1

                # 順便計算該最平超市的促銷週期提示
                c_info, _ = analyze_promo_cycles(df_full[(df_full['item_name'] == item_name) & (df_full['supermarket'] == best_shop)])
                if c_info and c_info.get('avg_cycle'):
                    cycle_hint = f"每{c_info['avg_cycle']}天一循環 (距上次{c_info['days_since_last']}天)"
                else:
                    cycle_hint = "週期累積中"

                wl_rows.append({
                    '狀態': '🎯 已達標！快入手' if is_hit else f'⏳ 差 ${eff_p - t_price:.2f}',
                    '貨品名稱': item_name,
                    '心水目標價': t_price,
                    '目前最低有效價': eff_p,
                    '最平超市': best_shop,
                    '促銷週期提示': cycle_hint,
                    '標準單價': best_row['unit_price_str'],
                    '特別優惠': best_row['offers']
                })

        wl_df = pd.DataFrame(wl_rows)
        m1, m2 = st.columns(2)
        m1.metric("📌 觀察清單總數", f"{len(st.session_state.watchlist)} 件")
        m2.metric("🎯 今日跌破目標價貨品", f"{hit_count} 件", "可立即入手" if hit_count > 0 else "繼續觀望")

        st.dataframe(
            wl_df,
            column_config={
                "心水目標價": st.column_config.NumberColumn(format="$%.2f"),
                "目前最低有效價": st.column_config.NumberColumn(format="$%.2f"),
            },
            use_container_width=True,
            hide_index=True
        )

        col_del1, col_del2 = st.columns([3, 1])
        with col_del1:
            to_remove = st.multiselect("選擇要從清單移除的貨品：", options=list(st.session_state.watchlist.keys()))
        with col_del2:
            st.markdown("<br>", unsafe_allow_html=True)
            if st.button("🗑️ 移除所選", use_container_width=True) and to_remove:
                for k in to_remove:
                    st.session_state.watchlist.pop(k, None)
                save_watchlist(st.session_state.watchlist)
                st.rerun()


# ==========================================
# 🔥 頁面 3：著數與降價掃瞄器 (支援折後有效價)
# ==========================================
elif page == MENU_DEAL_FINDER:
    st.subheader("🔥 跨超市著數與降價掃瞄器")
    st.markdown(f"自動掃瞄選定區間 (**{start_date}** 至 **{end_date}**) 內的價格變化，包含**多件優惠折算單價**！")

    use_eff = st.checkbox("✅ 納入「多件優惠 / 買一送一」折算後的實質單價計算降幅", value=True)
    price_col = 'effective_price' if use_eff else 'price'

    latest_date = df['date'].max()
    latest_df = df[df['date'] == latest_date].drop_duplicates(subset=['item_name', 'supermarket']).copy()
    past_df = df[df['date'] < latest_date].copy()

    if not past_df.empty:
        min_prices = past_df.groupby(['item_name', 'supermarket'])[price_col].min().reset_index()
        min_prices.rename(columns={price_col: 'period_min_price'}, inplace=True)
        latest_df = pd.merge(latest_df, min_prices, on=['item_name', 'supermarket'], how='left')

        prev_df = past_df.sort_values('date').groupby(['item_name', 'supermarket']).last().reset_index()
        prev_df = prev_df[['item_name', 'supermarket', price_col]].rename(columns={price_col: 'prev_price'})
        latest_df = pd.merge(latest_df, prev_df, on=['item_name', 'supermarket'], how='left')
    else:
        latest_df['period_min_price'] = None
        latest_df['prev_price'] = None

    latest_df['price_drop'] = latest_df['prev_price'] - latest_df[price_col]
    latest_df['drop_pct'] = (latest_df['price_drop'] / latest_df['prev_price']) * 100

    tab1, tab2, tab3 = st.tabs(["📉 區間最新降價 Top 20", "🏆 創區間最低價商品", "🏷️ 精選多件優惠 / 買一送一"])

    with tab1:
        st.markdown("### 📉 相比上次紀錄降價幅度最大 Top 20")
        drop_df = latest_df[latest_df['price_drop'] > 0].sort_values(by='drop_pct', ascending=False).head(20)
        
        if drop_df.empty:
            st.info("💡 選定時間區間內暫未偵測到價格下調的商品（各大超市價格持平）。")
        else:
            show_drop = drop_df[['item_name', 'brand', 'supermarket', 'price', 'effective_price', 'unit_price_str', 'prev_price', 'drop_pct', 'offers']].copy()
            show_drop.columns = ['貨品名稱', '品牌', '超市', '表面標價', '折後有效價', '標準單價', '變價前價格', '降幅 (%)', '特別優惠']
            st.dataframe(
                show_drop,
                column_config={
                    "表面標價": st.column_config.NumberColumn(format="$%.2f"),
                    "折後有效價": st.column_config.NumberColumn(format="$%.2f"),
                    "變價前價格": st.column_config.NumberColumn(format="$%.2f"),
                    "降幅 (%)": st.column_config.NumberColumn(format="-%.2f%%")
                },
                use_container_width=True, hide_index=True
            )
            st.download_button("📥 下載降價清單 (CSV)", show_drop.to_csv(index=False).encode('utf-8-sig'), "price_drops.csv", "text/csv")

    with tab2:
        st.markdown(f"### 🏆 達到選定區間 ({start_date} ~ {end_date}) 最低價的商品")
        atl_df = latest_df[latest_df[price_col] <= latest_df['period_min_price']].copy()
        if atl_df.empty:
            st.info("選定區間內暫無商品觸及新低價（或僅有單日數據）。")
        else:
            show_atl = atl_df[['item_name', 'brand', 'supermarket', 'price', 'effective_price', 'unit_price_str', 'period_min_price', 'offers']].copy()
            show_atl.columns = ['貨品名稱', '品牌', '超市', '表面標價', '折後有效價', '標準單價', '區間最低紀錄', '特別優惠']
            st.dataframe(
                show_atl,
                column_config={
                    "表面標價": st.column_config.NumberColumn(format="$%.2f"),
                    "折後有效價": st.column_config.NumberColumn(format="$%.2f"),
                    "區間最低紀錄": st.column_config.NumberColumn(format="$%.2f")
                },
                use_container_width=True, hide_index=True
            )
            st.download_button("📥 下載區間低價清單 (CSV)", show_atl.to_csv(index=False).encode('utf-8-sig'), "period_low_items.csv", "text/csv")

    with tab3:
        st.markdown("### 🏷️ 含有多件折扣 / 促銷的商品（已自動折算單件實質價）")
        kw = st.text_input("🔍 搜尋優惠關鍵字 (如：買一送一, 第2件半價, 買2件, 折)", value="買")
        offer_df = latest_df[latest_df['offers'].str.contains(kw, case=False, na=False)].copy()
        
        if offer_df.empty:
            st.warning(f"未找到包含「{kw}」優惠的商品。")
        else:
            show_offer = offer_df[['item_name', 'brand', 'supermarket', 'price', 'effective_price', 'unit_price_str', 'offers']].copy()
            show_offer.columns = ['貨品名稱', '品牌', '超市', '表面標價', '折後實質單價', '標準單價', '特別優惠說明']
            st.dataframe(
                show_offer,
                column_config={
                    "表面標價": st.column_config.NumberColumn(format="$%.2f"),
                    "折後實質單價": st.column_config.NumberColumn(format="$%.2f"),
                },
                use_container_width=True, hide_index=True
            )


# ==========================================
# 🛒 頁面 4：購物籃總價比價神器 (支援多件優惠折算)
# ==========================================
elif page == MENU_BASKET_CALC:
    st.subheader("🛒 跨超市購物籃組合格價神器")
    st.markdown(f"基於選定區間最新價格 (**{df['date'].max().strftime('%Y-%m-%d')}**)，自動計算**「去哪一家超市買最省錢」**以及**「分拆購買的最佳組合」**！")

    use_eff_basket = st.checkbox("✅ 購物籃採用「多件優惠折算後實質單價」計算 (適合願意湊多件優惠的精明買家)", value=True)
    b_price_col = 'effective_price' if use_eff_basket else 'price'

    latest_date = df['date'].max()
    latest_df = df[df['date'] == latest_date]
    all_items = sorted(latest_df['item_name'].unique().tolist())
    
    search_kw = st.text_input("🔍 關鍵字快速過濾貨品選單 (例如: 米, 奶粉, 紙巾)", "")
    filtered_items = [i for i in all_items if search_kw.lower() in i.lower()] if search_kw else all_items

    selected_basket_items = st.multiselect("請挑選加入購物籃的貨品：", options=filtered_items, default=filtered_items[:3] if len(filtered_items)>=3 else filtered_items)

    if not selected_basket_items:
        st.warning("請先在上方選擇至少一件貨品加入購物籃！")
    else:
        basket_df = latest_df[latest_df['item_name'].isin(selected_basket_items)]
        pivot_basket = basket_df.pivot_table(index='item_name', columns='supermarket', values=b_price_col, aggfunc='min')

        st.markdown("### 📋 購物籃貨品單價對比表")
        st.dataframe(pivot_basket.style.format("${:.2f}", na_rep="無售賣"), use_container_width=True)

        shop_totals = pivot_basket.sum(axis=0)
        
        st.markdown("### 💰 購物籃總價結算比較")
        cols = st.columns(len(shop_totals) + 1)
        best_split_cost = pivot_basket.min(axis=1).sum()
        
        for idx, (shop_name, total_val) in enumerate(shop_totals.items()):
            with cols[idx]:
                st.metric(f"全在【{shop_name}】買", f"${total_val:.2f}")
                
        with cols[-1]:
            st.metric("💡 跨超市分拆極限最省錢", f"${best_split_cost:.2f}", f"省 ${shop_totals.max() - best_split_cost:.2f}")

        st.info("💡 **最省錢購買建議**：")
        split_details = []
        for item in pivot_basket.index:
            row = pivot_basket.loc[item].dropna()
            if not row.empty:
                cheapest_shop = row.idxmin()
                min_p = row.min()
                offer_info = basket_df[(basket_df['item_name'] == item) & (basket_df['supermarket'] == cheapest_shop)]['offers'].iloc[0]
                offer_tag = f" *(優惠: {offer_info})*" if offer_info != '—' and use_eff_basket else ""
                split_details.append(f"- **{item}** ➔ 建議到 **{cheapest_shop}** 購買 (${min_p:.2f}){offer_tag}")
        st.markdown("\n".join(split_details))


# ==========================================
# ⚖️ 頁面 5：同類別標準單價比拼 (Unit Price Leaderboard)
# ==========================================
elif page == MENU_CAT_COMPARE:
    st.subheader("⚖️ 同類別貨品「標準單價」性價比排行榜")
    st.markdown("支援按**「每 100g / 每 100ml / 每件」**純數值排序，徹底排除大小包裝差異，找出同品類真正的性價比之王！")

    st.sidebar.header("📊 類別比較條件")
    cat1_list = sorted(df['cat1'].dropna().unique().tolist())
    selected_cat1 = st.sidebar.selectbox("1. 選擇主類別 (Cat1)", options=cat1_list)

    df_cat1 = df[df['cat1'] == selected_cat1]
    category_list = sorted(df_cat1['category'].dropna().unique().tolist())
    selected_category = st.sidebar.selectbox("2. 選擇子類別 (Category)", options=["全部子類別"] + category_list)

    df_cat = df_cat1 if selected_category == "全部子類別" else df_cat1[df_cat1['category'] == selected_category]

    latest_date = df_cat['date'].max()
    latest_cat_df = df_cat[df_cat['date'] == latest_date].copy()

    col_sort1, col_sort2 = st.columns(2)
    with col_sort1:
        sort_mode = st.radio(
            "排序方式：",
            options=["按標準單價由平至貴 ($/100g, $/100ml, $/件)", "按折後實質包裝總價由平至貴", "按表面標價由平至貴"],
            index=0
        )
    with col_sort2:
        available_units = sorted(latest_cat_df['unit_type'].unique().tolist())
        selected_unit_filter = st.multiselect("篩選計量單位（避免克數與件數混排）：", options=available_units, default=available_units)

    if selected_unit_filter:
        latest_cat_df = latest_cat_df[latest_cat_df['unit_type'].isin(selected_unit_filter)]

    if "標準單價" in sort_mode:
        latest_cat_df = latest_cat_df.sort_values(by=['unit_price_num', 'effective_price'], ascending=[True, True], na_position='last')
    elif "折後實質" in sort_mode:
        latest_cat_df = latest_cat_df.sort_values(by='effective_price', ascending=True)
    else:
        latest_cat_df = latest_cat_df.sort_values(by='price', ascending=True)

    st.subheader(f"📋 排行榜結果 (截至 {latest_date.strftime('%Y-%m-%d')}，共 {len(latest_cat_df)} 筆)")
    summary_table = latest_cat_df[['item_name', 'brand', 'supermarket', 'unit_price_str', 'unit_price_num', 'effective_price', 'price', 'offers']].copy()
    summary_table.columns = ['貨品名稱', '品牌', '超市', '標準單價標籤', '標準單價數值 ($)', '折後實質價 ($)', '表面標價 ($)', '特別優惠']
    
    st.dataframe(
        summary_table,
        column_config={
            "標準單價數值 ($)": st.column_config.NumberColumn(format="$%.2f", help="已自動扣除多件優惠後的每100g/100ml/每件純數值"),
            "折後實質價 ($)": st.column_config.NumberColumn(format="$%.2f"),
            "表面標價 ($)": st.column_config.NumberColumn(format="$%.2f"),
        },
        use_container_width=True, hide_index=True
    )
    st.download_button("📥 下載標準單價排行榜 (CSV)", summary_table.to_csv(index=False).encode('utf-8-sig'), "unit_price_rank.csv", "text/csv")


# ==========================================
# 🌐 頁面 6：全庫同籃通脹與超市平價勝率大盤
# ==========================================
elif page == MENU_CAT_OVERVIEW:
    st.subheader("🌐 全庫同籃通脹 (Same-Basket CPI) 與超市「平價王」勝率大盤")
    
    tab_cpi, tab_winrate = st.tabs(["📊 同店同貨品真實通脹 (Same-Basket CPI)", "🏆 超市「平價王」勝率排行榜 (Win-Rate)"])

    with tab_cpi:
        st.markdown("嚴格取**「期初與期末兩天均有在售的交集商品 (Intersection SKUs)」**計算平均價格變動，徹底消除個別高價商品缺貨或新品上架帶來的統計失真！")

        col_group, col_mode = st.columns(2)
        with col_group:
            group_col = st.selectbox("1. 選擇分類維度", options=["category (子類別)", "cat1 (主類別)"], index=0)
            col_name = "category" if "category" in group_col else "cat1"
        with col_mode:
            compare_mode = st.selectbox(
                "2. 選擇變動計算基準", 
                options=["整個選定區間首尾對比 (區間起點 vs 區間終點)", "固定週期: WoW (按週 7天)", "固定週期: MoM (按月 30天)", "固定週期: DoD (按日 1天)"], 
                index=0
            )

        latest_date = df['date'].max()
        earliest_date = df['date'].min()

        if earliest_date == latest_date:
            st.warning("⚠️ 選定日期區間僅包含單日數據，請在左側擴大日期範圍！")
        else:
            latest_slice = df[df['date'] == latest_date].drop_duplicates(subset=['item_name', 'supermarket'])
            
            if "整個選定區間首尾對比" in compare_mode:
                past_slice = df[df['date'] < latest_date].sort_values('date').groupby(['item_name', 'supermarket']).first().reset_index()
                period_label = f"同籃通脹率 ({start_date.strftime('%m/%d')}→{end_date.strftime('%m/%d')})"
            else:
                days_map = {"固定週期: DoD (按日 1天)": 1, "固定週期: WoW (按週 7天)": 7, "固定週期: MoM (按月 30天)": 30}
                days = days_map[compare_mode]
                target_date = latest_date - timedelta(days=days)
                past_candidates = df[df['date'] <= target_date]
                past_slice = past_candidates.sort_values('date').groupby(['item_name', 'supermarket']).last().reset_index() if not past_candidates.empty else pd.DataFrame()
                period_label = f"同籃通脹率 ({compare_mode.split(': ')[1].split()[0]})"

            if past_slice.empty:
                st.warning("⚠️ 對比期內缺乏歷史交集數據！")
            else:
                merged_cpi = pd.merge(
                    latest_slice[['item_name', 'supermarket', col_name, 'effective_price']],
                    past_slice[['item_name', 'supermarket', 'effective_price']],
                    on=['item_name', 'supermarket'],
                    suffixes=('_curr', '_past')
                )

                if merged_cpi.empty:
                    st.warning("⚠️ 找不到期初與期末重疊的在售商品！")
                else:
                    cat_cpi = merged_cpi.groupby(col_name).agg(
                        交集貨品數=('item_name', 'count'),
                        期初均價=('effective_price_past', 'mean'),
                        期末均價=('effective_price_curr', 'mean')
                    ).reset_index()

                    cat_cpi[period_label] = ((cat_cpi['期末均價'] - cat_cpi['期初均價']) / cat_cpi['期初均價']) * 100
                    cat_cpi = cat_cpi.rename(columns={col_name: '品類名稱'})

                    top_gainer = cat_cpi.sort_values(by=period_label, ascending=False).iloc[0]
                    top_loser = cat_cpi.sort_values(by=period_label, ascending=True).iloc[0]
                    avg_overall_change = cat_cpi[period_label].mean()

                    m1, m2, m3 = st.columns(3)
                    m1.metric("📊 全庫同籃真實通脹率", f"{avg_overall_change:+.2f}%", f"基於 {len(merged_cpi):,} 個重疊SKU", delta_color="inverse")
                    m2.metric("🔥 實質漲幅最高品類", f"{top_gainer['品類名稱']}", f"{top_gainer[period_label]:+.2f}%", delta_color="inverse")
                    m3.metric("❄️ 實質跌幅最大品類", f"{top_loser['品類名稱']}", f"{top_loser[period_label]:+.2f}%", delta_color="inverse")

                    st.markdown("---")
                    c_left, c_right = st.columns(2)
                    with c_left:
                        st.subheader("📈 實質漲幅 Top 10 品類")
                        fig_gain = px.bar(cat_cpi.sort_values(by=period_label, ascending=False).head(10), x=period_label, y='品類名稱', orientation='h', color=period_label, color_continuous_scale='Reds', text_auto='.2f%')
                        fig_gain.update_layout(yaxis={'categoryorder':'total ascending'}, showlegend=False)
                        st.plotly_chart(fig_gain, use_container_width=True)
                    with c_right:
                        st.subheader("📉 實質跌幅 Top 10 品類")
                        fig_lose = px.bar(cat_cpi.sort_values(by=period_label, ascending=True).head(10), x=period_label, y='品類名稱', orientation='h', color=period_label, color_continuous_scale='Blues_r', text_auto='.2f%')
                        fig_lose.update_layout(yaxis={'categoryorder':'total descending'}, showlegend=False)
                        st.plotly_chart(fig_lose, use_container_width=True)

                    st.dataframe(
                        cat_cpi.sort_values(by=period_label, ascending=False),
                        column_config={
                            "期初均價": st.column_config.NumberColumn(format="$%.2f"),
                            "期末均價": st.column_config.NumberColumn(format="$%.2f"),
                            period_label: st.column_config.NumberColumn(format="%+.2f%%")
                        },
                        use_container_width=True, hide_index=True
                    )
                    st.download_button("📥 下載同籃通脹報告 (CSV)", cat_cpi.to_csv(index=False).encode('utf-8-sig'), "same_basket_cpi.csv", "text/csv")

    with tab_winrate:
        st.markdown("### 🏆 各大超市「全網最低價勝率」排行榜")
        st.markdown("統計在**「多間超市同時有售」**的競爭商品中，哪間超市提供全網最低實質價格的次數最多！")

        latest_date = df['date'].max()
        latest_snap = df[df['date'] == latest_date].drop_duplicates(subset=['item_name', 'supermarket']).copy()

        item_shop_counts = latest_snap.groupby('item_name')['supermarket'].nunique()
        competitive_items = item_shop_counts[item_shop_counts >= 2].index
        comp_df = latest_snap[latest_snap['item_name'].isin(competitive_items)].copy()

        if comp_df.empty:
            st.info("目前缺乏多間超市同時售賣的重疊商品可供計算勝率。")
        else:
            min_price_per_item = comp_df.groupby('item_name')['effective_price'].transform('min')
            comp_df['is_lowest'] = comp_df['effective_price'] <= (min_price_per_item + 0.001)

            win_stats = comp_df.groupby('supermarket').agg(
                有售競爭貨品總數=('item_name', 'count'),
                全網最平次數=('is_lowest', 'sum'),
                平均實質售價=('effective_price', 'mean')
            ).reset_index()

            win_stats['平價王勝率 (%)'] = (win_stats['全網最平次數'] / win_stats['有售競爭貨品總數']) * 100
            win_stats = win_stats.sort_values(by='平價王勝率 (%)', ascending=False).rename(columns={'supermarket': '超市'})

            col_w1, col_w2 = st.columns([1.2, 1])
            with col_w1:
                fig_win = px.bar(
                    win_stats, x='超市', y='平價王勝率 (%)', color='超市',
                    title=f"各大超市平價勝率對比 (共 {len(competitive_items):,} 件重疊競爭商品)",
                    text_auto='.1f%'
                )
                fig_win.update_layout(showlegend=False)
                st.plotly_chart(fig_win, use_container_width=True)
            with col_w2:
                st.markdown("#### 📋 勝率詳細統計表")
                st.dataframe(
                    win_stats,
                    column_config={
                        "平均實質售價": st.column_config.NumberColumn(format="$%.2f"),
                        "平價王勝率 (%)": st.column_config.NumberColumn(format="%.1f%%")
                    },
                    use_container_width=True, hide_index=True
                )


# ==========================================
# ⚔️ 頁面 7：消委會對標 Benchmark 模組
# ==========================================
elif page == MENU_BENCHMARK:
    st.subheader("⚔️ 消委會「網上價格一覽通」對標基準測試 (Benchmark)")
    st.markdown("評估我們的系統與香港消委會 (Consumer Council) 官方 App 在**覆蓋率**、**演算法能力**與**決策深度**上的對比。")

    total_skus = df['item_name'].nunique()
    total_records = len(df)
    council_skus = 2800
    
    sku_coverage_pct = (total_skus / council_skus) * 100
    parsed_success_cnt = len(df[df['unit_price_str'] != '—'])
    parsing_rate = (parsed_success_cnt / total_records) * 100 if total_records > 0 else 0
    promo_parsed_cnt = len(df[df['effective_price'] < df['price']])

    st.markdown("### 📊 1. 數據涵蓋量與智能解析能力對標")
    b1, b2, b3, b4 = st.columns(4)
    with b1:
        st.metric("區間內獨立 SKUs 數", f"{total_skus:,} 件", f"對標消委會 ({sku_coverage_pct:.1f}%)")
    with b2:
        st.metric("消委會官方 SKUs 數", f"{council_skus:,} 件", "固定標的範圍")
    with b3:
        st.metric("標準單價解析率", f"{parsing_rate:.1f}%", f"{parsed_success_cnt:,} 條已標準化")
    with b4:
        st.metric("多件優惠自動折算", f"{promo_parsed_cnt:,} 條", "買一送一/多件折扣")

    st.markdown("---")
    st.markdown("### 🥊 2. 核心功能矩陣對比 (Feature Audit Matrix)")
    matrix_data = {
        "分析功能維度": [
            "1. 跨超市現價比較",
            "2. 多件優惠實質單價折算 (買2件/買一送一)",
            "3. 促銷週期預測 (平均減價間隔與倒數)",
            "4. 單位標準價 ($/100g, $/件) 橫向排序",
            "5. 個人常買觀察清單與目標價提醒",
            "6. 智能買入訊號建議 (🟢/🟡/🔴)",
            "7. 全庫同籃通脹 (Same-Basket CPI) 與勝率榜"
        ],
        "🏛️ 消委會 網上價格一覽通": ["🟢 支援", "🔴 無 (僅文字顯示優惠)", "🔴 無 (僅顯示過去7/30天最低價)", "🟡 僅文字標註，無法跨品牌排序", "🟢 支援", "🔴 無 (需用戶自判)", "🔴 無"],
        "🚀 我們的智能決策系統": ["🟢 支援", "🟢 正則表達式自動折算實質單價", "🟢 自動識別歷史低位波段並推算下次減價日", "🟢 支援純數值性價比一鍵排序", "🟢 支援目標價與週期雙重提醒", "🟢 雙重維度演算法 (橫與縱)", "🟢 支援交集 CPI 與超市平價勝率"]
    }
    st.dataframe(pd.DataFrame(matrix_data), use_container_width=True, hide_index=True)


# ==========================================
# 📈 頁面 8：單一品類價格變動與通脹分析
# ==========================================
elif page == MENU_MACRO_INSIGHTS:
    st.sidebar.header("📉 品類宏觀分析條件")
    cat1_list = sorted(df['cat1'].dropna().unique().tolist())
    selected_cat1 = st.sidebar.selectbox("選擇分析主類別 (Cat1)", options=cat1_list)

    df_macro = df[df['cat1'] == selected_cat1]
    daily_avg = df_macro.groupby('date')['effective_price'].mean().reset_index().sort_values('date')

    st.subheader(f"📊 【{selected_cat1}】品類區間均價走勢圖 ({start_date} 至 {end_date})")
    
    if len(daily_avg) >= 2:
        start_avg = daily_avg.iloc[0]['effective_price']
        end_avg = daily_avg.iloc[-1]['effective_price']
        period_diff = end_avg - start_avg
        period_pct = (period_diff / start_avg * 100) if start_avg > 0 else 0
        
        c1, c2, c3 = st.columns(3)
        c1.metric("區間期初均價", f"${start_avg:.2f}", daily_avg.iloc[0]['date'].strftime('%Y-%m-%d'))
        c2.metric("區間期末均價", f"${end_avg:.2f}", daily_avg.iloc[-1]['date'].strftime('%Y-%m-%d'))
        c3.metric("選定區間整體漲跌", f"{period_pct:+.2f}%", f"${period_diff:+.2f}", delta_color="inverse")

    fig_macro = px.line(daily_avg, x='date', y='effective_price', title=f"{selected_cat1} 折後平均價格趨勢", markers=True)
    fig_macro.update_layout(hovermode="x unified")
    st.plotly_chart(fig_macro, use_container_width=True)
