import os
import time
import math
import json
import re
from datetime import datetime, timedelta, timezone
import concurrent.futures
import yfinance as yf
from bs4 import BeautifulSoup

# ==========================================
# 參數與設定
# ==========================================
HTML_FILE = "index.html"
OUTPUT_FILE = "index.html"
CACHE_FILE = "ticker_cache.json"
MARKET_TXT = "台股清單.txt"

# 使用 7d 確保跨時區（台/日/韓/美股）與連假休市時仍能取得至少兩個交易日收盤價
DOWNLOAD_PERIOD = "7d"

# 股息快取有效天數、單次線上更新上限、合理殖利率上限（過濾異常污染資料）
DIVIDEND_CACHE_TTL_DAYS = 30
MAX_DIVIDEND_REFRESH_PER_RUN = 40
MAX_SANE_YIELD_PCT = 30.0

TAIPEI_TZ = timezone(timedelta(hours=8))


def load_market_map(txt_path=MARKET_TXT):
    """
    解析台股清單.txt，建立台股代碼到上市/上櫃 (.TW/.TWO) 的精確對照字典。
    """
    market_map = {}
    if not os.path.exists(txt_path):
        print(f"[WARNING] 找不到台股清單檔案: {txt_path}，將預設為上市 (.TW)")
        return market_map

    pattern = re.compile(r"'\s*(\d{4,})\s*'\s*:\s*'.*?'\s*,\s*#\s*\[(上市|上櫃)\]")
    try:
        with open(txt_path, 'r', encoding='utf-8') as f:
            content = f.read()
        matches = pattern.findall(content)
        for code, market in matches:
            market_map[code] = f"{code}.TW" if market == "上市" else f"{code}.TWO"
        print(f"成功解析 {len(market_map)} 檔台股上市櫃對照表。")
    except Exception as e:
        print(f"[WARNING] 解析台股清單時出錯: {e}")
    return market_map


def find_ticker_tags(soup):
    """
    找出所有個股連結 <a> 標籤（相容 stock-card / ticker / global-ticker）。
    """
    return soup.find_all(
        'a',
        class_=lambda c: c and ('ticker' in c.split() or 'global-ticker' in c.split())
    )


def resolve_ticker_from_tag(tag, market_map):
    """
    從 <a> 標籤的 href 解析出對應的 Yahoo Finance Ticker 代號。
    """
    href = tag.get('href', '')
    if 'statementdog.com/analysis/' in href:
        code = href.rstrip('/').split('/')[-1]
        return market_map.get(code, f"{code}.TW")
    if 'finance.yahoo.com/quote/' in href:
        return href.rstrip('/').split('/')[-1]
    return None


def load_dividend_cache(cache_path=CACHE_FILE):
    """
    載入股息快取，並自動清除舊版非字典格式或殖利率異常（> 30%）的項目。
    """
    cache = {}
    cleaned = False
    if os.path.exists(cache_path):
        try:
            with open(cache_path, 'r', encoding='utf-8') as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                for key, val in raw.items():
                    if not isinstance(val, dict):
                        cleaned = True
                        continue
                    yield_pct = val.get('yield_pct', 0.0)
                    if isinstance(yield_pct, (int, float)) and yield_pct > MAX_SANE_YIELD_PCT:
                        cleaned = True
                        continue
                    cache[key] = val
            else:
                cleaned = True
        except Exception as e:
            print(f"[WARNING] 讀取快取檔案失敗，將重建快取: {e}")
            cleaned = True
    return cache, cleaned


def save_dividend_cache(cache, cache_path=CACHE_FILE):
    """
    將股息快取寫入 JSON 檔案。
    """
    try:
        with open(cache_path, 'w', encoding='utf-8') as f:
            json.dump(cache, f, ensure_ascii=False, indent=2, sort_keys=True)
    except Exception as e:
        print(f"[WARNING] 寫入快取檔案失敗: {e}")


def is_cache_fresh(entry, today):
    """
    判斷快取項目是否由 Yahoo Finance 取得且尚未超過有效天數。
    """
    if not isinstance(entry, dict) or entry.get('dividend_rate') is None:
        return False
    updated_at = entry.get('updated_at')
    if not updated_at:
        return False
    try:
        updated_date = datetime.strptime(updated_at, '%Y-%m-%d').date()
        return (today - updated_date).days < DIVIDEND_CACHE_TTL_DAYS
    except ValueError:
        return False


def parse_html_for_dividends(soup, market_map, cache):
    """
    針對快取中尚無資料的個股，從現有 HTML（新版 data-* 屬性或舊版 span.quant-data）
    提取合理範圍內（0 < 殖利率 <= 30%）的殖利率作為初始參考值。
    """
    a_tags = find_ticker_tags(soup)
    span_pattern = re.compile(r"\[\$?([\d\.]+)\s*\|\s*([▲▼\-]?\s*[\d\.]+)%\s*\|\s*殖\s*([\d\.]+)%\]")

    updated_cache = False
    for tag in a_tags:
        resolved_ticker = resolve_ticker_from_tag(tag, market_map)
        if not resolved_ticker:
            continue

        ticker_entry = cache.get(resolved_ticker)
        if isinstance(ticker_entry, dict) and ticker_entry.get('dividend_rate') is not None:
            continue

        price = None
        yield_pct = None

        # 優先讀取新版卡片的 data-price / data-yield 屬性
        if tag.get('data-price') and tag.get('data-yield'):
            try:
                price = float(tag['data-price'])
                yield_pct = float(tag['data-yield'])
            except ValueError:
                price = yield_pct = None

        # 相容舊版 <span class="quant-data">
        if price is None or yield_pct is None:
            span = tag.find_next_sibling('span', class_='quant-data')
            if span:
                match = span_pattern.search(span.text)
                if match:
                    try:
                        price = float(match.group(1))
                        yield_pct = float(match.group(3))
                    except ValueError:
                        price = yield_pct = None

        if price and yield_pct and price > 0 and 0 < yield_pct <= MAX_SANE_YIELD_PCT:
            div_rate = round((price * yield_pct / 100.0), 4)
            cache[resolved_ticker] = {
                "dividend_rate": div_rate,
                "last_price": price,
                "yield_pct": yield_pct,
                "source": "html_seed"
            }
            updated_cache = True

    return updated_cache


def extract_dividend_rate_from_info(info, fallback_price):
    """
    從 yfinance Ticker.info 安全提取每股年度配息金額。
    優先採用金額欄位（trailingAnnualDividendRate / dividendRate），
    避免 dividendYield 在不同 yfinance 版本間的百分比/小數單位歧義。
    """
    price = info.get('previousClose') or info.get('regularMarketPreviousClose') or fallback_price
    valid_price = isinstance(price, (int, float)) and not math.isnan(price) and price > 0

    for rate_key in ('trailingAnnualDividendRate', 'dividendRate'):
        val = info.get(rate_key)
        if isinstance(val, (int, float)) and not math.isnan(val) and val > 0:
            rate = round(float(val), 4)
            if not valid_price or (rate / float(price)) * 100.0 <= MAX_SANE_YIELD_PCT:
                return rate

    if not valid_price:
        return 0.0

    # trailingAnnualDividendYield 在 yfinance 中固定為小數（例如 0.035 = 3.5%）
    trailing_yield = info.get('trailingAnnualDividendYield')
    if isinstance(trailing_yield, (int, float)) and not math.isnan(trailing_yield) and trailing_yield > 0:
        yield_pct = float(trailing_yield) * 100.0
        if yield_pct <= MAX_SANE_YIELD_PCT:
            return round(float(trailing_yield) * float(price), 4)

    # 新版 yfinance 的 dividendYield 為百分比數值（例如 3.5 = 3.5%）
    div_yield = info.get('dividendYield')
    if isinstance(div_yield, (int, float)) and not math.isnan(div_yield) and div_yield > 0:
        if float(div_yield) <= MAX_SANE_YIELD_PCT:
            return round((float(div_yield) / 100.0) * float(price), 4)

    return 0.0


def get_ticker_dividend(ticker, curr_price, cache, today, refresh_budget, cache_dirty):
    """
    取得個股每股年度配息：
    1. 若快取有效（30 天內由 yfinance 更新），直接回傳快取值。
    2. 若無快取或已過期，且本次仍有線上更新配額，則呼叫 yfinance 取得最新配息並更新快取。
    3. 若超過單次配額，暫時沿用舊快取（或 0.0），留待下次排程續抓。
    """
    ticker_entry = cache.get(ticker)
    if is_cache_fresh(ticker_entry, today):
        return ticker_entry['dividend_rate']

    if refresh_budget[0] <= 0:
        if isinstance(ticker_entry, dict) and ticker_entry.get('dividend_rate') is not None:
            return ticker_entry['dividend_rate']
        return 0.0

    refresh_budget[0] -= 1
    try:
        print(f"-> 線上更新 {ticker} 股息資訊中（剩餘配額: {refresh_budget[0]}）...")
        stock = yf.Ticker(ticker)
        info = stock.info or {}
        div_rate = extract_dividend_rate_from_info(info, curr_price)
        price_ref = curr_price if curr_price and curr_price > 0 else (
            info.get('previousClose') or info.get('regularMarketPreviousClose') or 0.0
        )
        yield_pct = round((div_rate / price_ref) * 100, 2) if (div_rate and price_ref > 0) else 0.0

        cache[ticker] = {
            "dividend_rate": div_rate,
            "last_price": round(float(price_ref), 2) if price_ref else 0.0,
            "yield_pct": yield_pct,
            "updated_at": today.strftime('%Y-%m-%d'),
            "source": "yfinance"
        }
        cache_dirty[0] = True
        time.sleep(1.0)  # 安全間隔，避免觸發 Rate Limit
        return div_rate
    except Exception as e:
        print(f"[WARNING] 線上獲取 {ticker} 股息失敗: {e}")
        if isinstance(ticker_entry, dict) and ticker_entry.get('dividend_rate') is not None:
            return ticker_entry['dividend_rate']
        return 0.0


def download_single_ticker_fallback(ticker):
    """
    當 yf.download 批次下載失敗或缺失時的安全單一補抓回退函數。
    """
    try:
        stock = yf.Ticker(ticker)
        hist = stock.history(period=DOWNLOAD_PERIOD)
        if hist is not None and not hist.empty and 'Close' in hist:
            closes = hist['Close'].dropna()
            if len(closes) >= 2:
                prev_close = float(closes.iloc[-2])
                curr_price = float(closes.iloc[-1])
                return ticker, prev_close, curr_price
            elif len(closes) == 1:
                curr_price = float(closes.iloc[0])
                return ticker, curr_price, curr_price
    except Exception:
        pass
    return ticker, None, None


def build_card_metrics_html(price, pct_change, yield_pct):
    """
    生成新版個股卡片底部的報價與漲跌幅 HTML 區塊（<div class="stock-metrics">）。
    """
    if pct_change > 0:
        dir_cls = "up"
        change_str = f"▲ {abs(pct_change)}%"
    elif pct_change < 0:
        dir_cls = "down"
        change_str = f"▼ {abs(pct_change)}%"
    else:
        dir_cls = "flat"
        change_str = "0.0%"

    signal_html = ""
    signal_attr = ""
    if pct_change >= 5.0:
        signal_html = '<span class="sig-tag sig-hot" title="強勢 ≥5%">🔥</span>'
        signal_attr = "hot"
    elif pct_change <= -3.0:
        signal_html = '<span class="sig-tag sig-risk" title="風險 ≤-3%">⚠️</span>'
        signal_attr = "risk"

    metrics_html = (
        f'<div class="stock-metrics">'
        f'<span class="stock-price">${price}</span>'
        f'<span class="stock-change {dir_cls}">{change_str}{signal_html}</span>'
        f'<span class="stock-yield">殖 {yield_pct}%</span>'
        f'</div>'
    )
    return metrics_html, signal_attr


def update_ticker_tag(tag, price_val, pct_change, yield_pct):
    """
    更新個股標籤的量化數據：
    - 若為新版 stock-card，直接更新 data-* 屬性與內部 .stock-metrics。
    - 若為手動新增的純文字 <a> 標籤，自動升級為完整 stock-card 結構。
    """
    classes = tag.get('class', [])
    if 'stock-card' not in classes:
        raw_text = tag.get_text(strip=True)
        m = re.match(r'^(.*?)\s*\(([^)]+)\)\s*$', raw_text)
        if m:
            s_name, s_code = m.group(1).strip(), m.group(2).strip()
        else:
            s_name = raw_text
            s_code = tag.get('href', '').rstrip('/').split('/')[-1]

        is_global = 'global-ticker' in classes or 'finance.yahoo.com' in tag.get('href', '')
        new_classes = ['stock-card', 'ticker']
        if is_global:
            new_classes.append('global-ticker')
        tag['class'] = new_classes
        tag['rel'] = ['noopener', 'noreferrer']
        tag['data-name'] = s_name
        tag['data-code'] = s_code
        tag['data-market'] = 'global' if is_global else 'tw'

        # 繼承所屬聯盟與族群資訊
        league_parent = tag.find_parent('div', class_='league-block')
        if league_parent and league_parent.get('data-league'):
            tag['data-league'] = league_parent['data-league']
        sector_parent = tag.find_parent('section', class_='sector-card')
        if sector_parent and sector_parent.get('data-sector'):
            tag['data-sector'] = sector_parent['data-sector']
            sec_name_el = sector_parent.find('h2', class_='sector-name')
            if sec_name_el:
                tag['data-sector-name'] = sec_name_el.get_text(strip=True)[:4]

        # 清除舊文字並建立 .stock-top
        tag.clear()
        top_soup = BeautifulSoup(
            f'<div class="stock-top"><span class="stock-name">{s_name}</span>'
            f'<span class="stock-code">{s_code}</span></div>',
            'html.parser'
        ).div
        tag.append(top_soup)

        # 移除可能殘留的舊版相鄰 <span class="quant-data">
        next_sibling = tag.find_next_sibling()
        if next_sibling and next_sibling.name == 'span' and 'quant-data' in next_sibling.get('class', []):
            next_sibling.decompose()

    metrics_html, signal_attr = build_card_metrics_html(price_val, pct_change, yield_pct)
    tag['data-price'] = str(price_val)
    tag['data-change'] = str(pct_change)
    tag['data-yield'] = str(yield_pct)
    tag['data-signal'] = signal_attr

    new_metrics = BeautifulSoup(metrics_html, 'html.parser').div
    existing_metrics = tag.find('div', class_='stock-metrics')
    if existing_metrics:
        existing_metrics.replace_with(new_metrics)
    else:
        tag.append(new_metrics)


def main():
    start_time = time.time()
    now_tw = datetime.now(TAIPEI_TZ)
    today_tw = now_tw.date()
    print(f"[{now_tw.strftime('%Y-%m-%d %H:%M:%S')} UTC+8] 開始更新 AI 量化總表...")

    if not os.path.exists(HTML_FILE):
        print(f"[ERROR] 找不到 HTML 檔案: {HTML_FILE}")
        return

    with open(HTML_FILE, 'r', encoding='utf-8') as file:
        soup = BeautifulSoup(file.read(), 'html.parser')

    # 1. 載入台股清單對照字典
    market_map = load_market_map(MARKET_TXT)

    # 2. 載入並清理股息快取，並從 HTML 補齊合理範圍內的初始種子值
    dividend_cache, cache_cleaned = load_dividend_cache(CACHE_FILE)
    seeded_from_html = parse_html_for_dividends(soup, market_map, dividend_cache)
    cache_dirty = [cache_cleaned or seeded_from_html]

    # 3. 收集所有 Ticker，並建立 Ticker 與 a 標籤的映射
    a_tags = find_ticker_tags(soup)
    ticker_to_tags = {}
    all_tickers = set()

    for tag in a_tags:
        resolved_ticker = resolve_ticker_from_tag(tag, market_map)
        if resolved_ticker:
            all_tickers.add(resolved_ticker)
            ticker_to_tags.setdefault(resolved_ticker, []).append(tag)

    all_tickers_list = sorted(all_tickers)
    print(f"共解析出 {len(all_tickers_list)} 檔不重複個股標籤。")

    # 4. 批次下載價格數據（period=7d 確保跨時區與連假皆可取得前一日與最新收盤價）
    print(f"正在透過單一批次請求下載所有價格數據 (period={DOWNLOAD_PERIOD})...")
    price_data = {}
    if all_tickers_list:
        try:
            batch_df = yf.download(
                all_tickers_list,
                period=DOWNLOAD_PERIOD,
                group_by='ticker',
                progress=False
            )

            for ticker in all_tickers_list:
                try:
                    if len(all_tickers_list) == 1:
                        df = batch_df
                    else:
                        df = batch_df[ticker]

                    if df is None or df.empty or 'Close' not in df:
                        continue

                    closes = df['Close'].dropna()
                    if len(closes) >= 2:
                        prev_close = float(closes.iloc[-2])
                        curr_price = float(closes.iloc[-1])
                        price_data[ticker] = (prev_close, curr_price)
                    elif len(closes) == 1:
                        curr_price = float(closes.iloc[0])
                        price_data[ticker] = (curr_price, curr_price)
                except Exception:
                    pass
        except Exception as e:
            print(f"[WARNING] 批次下載出錯，將啟動 Fallback 回退機制: {e}")

    # 5. 針對下載失敗或缺失的個股，啟動低頻率安全回退重試
    missing_tickers = [t for t in all_tickers_list if t not in price_data]
    if missing_tickers:
        print(f"共有 {len(missing_tickers)} 檔個股價格缺失，啟動低頻率安全回退重試...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
            futures = {}
            for idx, t in enumerate(missing_tickers):
                if idx > 0:
                    time.sleep(0.35)
                futures[executor.submit(download_single_ticker_fallback, t)] = t

            for future in concurrent.futures.as_completed(futures):
                ticker = futures[future]
                try:
                    t, prev_close, curr_price = future.result()
                    if curr_price is not None:
                        price_data[t] = (prev_close, curr_price)
                        print(f"  [RETRY SUCCESS] {t}")
                    else:
                        print(f"  [RETRY FAILED] {t}")
                except Exception as e:
                    print(f"  [RETRY ERROR] {ticker}: {e}")

    # 6. 計算與更新 HTML 個股卡片
    up_count = 0
    down_count = 0
    strong_count = 0
    success_count = 0
    refresh_budget = [MAX_DIVIDEND_REFRESH_PER_RUN]

    ordered_tickers = sorted(
        price_data.keys(),
        key=lambda t: (
            0 if t not in dividend_cache else (1 if not dividend_cache[t].get('updated_at') else 2),
            t
        )
    )

    for ticker in ordered_tickers:
        prev_close, curr_price = price_data[ticker]
        if curr_price is None or math.isnan(curr_price) or curr_price <= 0:
            continue

        # 計算漲跌幅
        if prev_close is not None and not math.isnan(prev_close) and prev_close > 0:
            pct_change = round(((curr_price - prev_close) / prev_close) * 100, 2)
        else:
            pct_change = 0.0

        # 獲取或更新該個股股利資訊 (Lazy-load + TTL 快取)
        div_rate = get_ticker_dividend(
            ticker, curr_price, dividend_cache, today_tw, refresh_budget, cache_dirty
        )

        # 計算殖利率 = 每股配息 / 最新股價 * 100（並防禦極端異常值）
        raw_yield = round((div_rate / curr_price) * 100, 2) if (div_rate and curr_price > 0) else 0.0
        yield_pct = raw_yield if raw_yield <= MAX_SANE_YIELD_PCT else 0.0

        success_count += 1
        if pct_change > 0:
            up_count += 1
            if pct_change >= 5.0:
                strong_count += 1
        elif pct_change < 0:
            down_count += 1

        price_val = round(curr_price, 2)
        for tag in ticker_to_tags[ticker]:
            update_ticker_tag(tag, price_val, pct_change, yield_pct)

    if cache_dirty[0]:
        save_dividend_cache(dividend_cache, CACHE_FILE)
        print(f"已更新並儲存股息快取至 {CACHE_FILE}（共 {len(dividend_cache)} 筆）。")

    # 7. 更新 Hero 數據面板（使用台灣時間 UTC+8 與正確符號 ≥5%）
    neutral_count = success_count - up_count - down_count
    updated_time_str = datetime.now(TAIPEI_TZ).strftime('%Y-%m-%d %H:%M (UTC+8)')
    hero_html = f"""
  <div class="hero-stats">
    <div class="hero-stat-item hero-stat-total">
      <span>📡 監測雷達</span>
      <span class="stat-num">{success_count}</span>
      <span>檔</span>
    </div>
    <div class="hero-stat-item hero-stat-up">
      <span>🔥 上漲</span>
      <span class="stat-num">{up_count}</span>
      <span>家 &nbsp;|&nbsp; 強勢 ≥5%</span>
      <span class="stat-num">{strong_count}</span>
      <span>家</span>
    </div>
    <div class="hero-stat-item hero-stat-down">
      <span>🧊 下跌</span>
      <span class="stat-num">{down_count}</span>
      <span>家</span>
    </div>
    <div class="hero-stat-item hero-stat-time">
      <span>⏱ 更新</span>
      <span class="stat-num">{updated_time_str}</span>
    </div>
  </div>
    """
    hero_soup = BeautifulSoup(hero_html, 'html.parser')
    existing_hero = soup.find('div', class_='hero-stats')

    if existing_hero:
        existing_hero.replace_with(hero_soup)
    else:
        header_top = soup.find('div', class_='header-top')
        if header_top:
            header_top.insert_after(hero_soup)

    # 8. 寫回檔案
    with open(OUTPUT_FILE, 'w', encoding='utf-8') as file:
        file.write(str(soup))

    elapsed_time = round(time.time() - start_time, 2)
    print(f"\n{'='*50}")
    print(f"[{datetime.now(TAIPEI_TZ).strftime('%Y-%m-%d %H:%M:%S')} UTC+8] 更新完畢！總耗時: {elapsed_time} 秒")
    print(f"  總個股: {len(all_tickers_list)} 檔 | 成功: {success_count} | 失敗: {len(all_tickers_list) - success_count}")
    print(f"  今日上漲: {up_count} | 今日下跌: {down_count} | 平盤: {neutral_count}")
    print(f"  強勢 (>=5%): {strong_count} 檔")
    print(f"  數據已成功更新並寫入 {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
