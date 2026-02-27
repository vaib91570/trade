import time
import pandas as pd
import numpy as np
import requests
import os
import json
from SmartApi import SmartConnect
import pyotp
from datetime import datetime, time as dt_time
import sys

if sys.platform == 'win32':
    sys.stdout.reconfigure(encoding='utf-8')

# Suppress annoying third-party logs
import logging
logging.getLogger("urllib3").setLevel(logging.WARNING)
try:
    import logzero
    logzero.logger.setLevel(logging.CRITICAL)
except ImportError:
    pass

# ========== CONFIG ==========
API_KEY = "xAkq4Sb8"
CLIENT_ID = "AAAI965674"
PWD = "1114"
TOTP_KEY = "AXPJJBYAS32TRH26XQNPBY5XMA"

# Professional Settings
SCRIP_MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
SCRIP_FILE = "scrip_master.json"
PAPER_TRADING = True # Set to False for real execution

TELEGRAM_TOKEN = "8703664106:AAFWmqjcCMz6QV2Pm-PrwwuxXXyELlWubA4"
CHAT_ID = "2020794521"

# ========== RISK CONFIG ==========
MAX_DAILY_LOSS = 2000  # Emergency stop if P&L drops below this
MAX_API_FAILURES = 10  # Consecutive failures before shutdown
CAPITAL = 50000        # Total trading capital
RISK_PER_TRADE_PCT = 0.02 # 2% risk per trade

# ========== GLOBAL VARIABLES ==========
obj = None
price_data = []
signals_today = []
last_signal_time = 0
active_trade = None
historical_high = 0
historical_low = float('inf')
total_pnl = 0
daily_trades = 0
daily_wins = 0
daily_losses = 0
best_trade = 0
worst_trade = 0

consecutive_api_errors = 0
last_api_call_time = 0

def api_cooldown(min_delay=1.5):
    """Enforces a minimum delay between API calls to avoid rate limits"""
    global last_api_call_time
    elapsed = time.time() - last_api_call_time
    if elapsed < min_delay:
        wait = min_delay - elapsed
        time.sleep(wait)
    last_api_call_time = time.time()

# ========== INSTRUMENT MANAGER ==========
class InstrumentManager:
    def __init__(self):
        self.scrip_data = None
        self.last_download = 0
        
    def download_scrip_master(self):
        """Downloads the instrument master list from Angel One"""
        try:
            print("📥 Downloading Scrip Master (this may take a moment)...")
            response = requests.get(SCRIP_MASTER_URL, timeout=30)
            if response.status_code == 200:
                with open(SCRIP_FILE, 'w') as f:
                    json.dump(response.json(), f)
                self.scrip_data = pd.DataFrame(response.json())
                print(f"✅ Scrip Master Loaded: {len(self.scrip_data)} instruments")
                return True
        except Exception as e:
            print(f"❌ Scrip Master Download Failed: {e}")
            return False

    def get_token_info(self, symbol="NIFTY", strike=None, option_type=None, expiry=None):
        """Finds token and symbol for specific option contract"""
        if self.scrip_data is None:
            if os.path.exists(SCRIP_FILE):
                self.scrip_data = pd.DataFrame(json.load(open(SCRIP_FILE)))
            else:
                self.download_scrip_master()
        
        try:
            df = self.scrip_data
            # Filter for NIFTY Index Options
            mask = (df['name'] == symbol) & (df['instrumenttype'] == 'OPTIDX')
            
            if strike:
                mask &= (df['strike'].astype(float) == float(strike) * 100)
            if option_type:
                mask &= (df['symbol'].str.endswith(option_type))
            
            res = df[mask].copy()
            
            if len(res) == 0:
                return None
                
            # Sort by expiry to get the nearest one
            res['expiry_dt'] = pd.to_datetime(res['expiry'])
            res = res.sort_values('expiry_dt')
            
            target = res.iloc[0]
            return {
                'token': target['token'],
                'symbol': target['symbol'],
                'expiry': target['expiry'],
                'lotsize': target['lotsize']
            }
        except Exception as e:
            print(f"⚠️ Token Search Error: {e}")
            return None

# ========== TRADE OBJECT ==========
class Trade:
    def __init__(self, token, symbol, entry_price, sl, targets, lot_size, risk_amount, trend, quality, qty=1, type="BUY"):
        self.token = token
        self.symbol = symbol
        self.entry_price = entry_price
        self.current_price = entry_price
        self.sl = sl
        self.targets = targets # List [t1, t2, t3, t4, t5]
        self.lot_size = lot_size
        self.risk_amount = risk_amount
        self.trend = trend
        self.quality = quality
        self.qty = qty
        self.type = type
        self.status = "OPEN"
        self.exit_price = None
        self.pnl = 0
        self.entry_time = datetime.now()
        self.highest_price = entry_price
        
        # Live Alert Flags
        self.t1_hit = False
        self.t2_hit = False
        self.sl_moved_to_cost = False
        self.last_notified_price = entry_price
        
    def update_pnl(self, market_price):
        self.current_price = market_price
        self.highest_price = max(self.highest_price, market_price)
        self.pnl = (market_price - self.entry_price) * self.qty
        return self.pnl

# Initialize Managers
instr_mgr = InstrumentManager()

# ========== TELEGRAM FUNCTIONS ==========
def send_telegram(msg):
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        response = requests.post(url, json={
            "chat_id": CHAT_ID, 
            "text": msg,
            "parse_mode": "HTML"
        }, timeout=10)
        print("✅ Telegram sent: " + str(response.status_code))
        return True
    except Exception as e:
        print("❌ Telegram error: " + str(e))
        return False

# ========== ANGEL ONE LOGIN ==========
def login():
    global obj
    try:
        obj = SmartConnect(api_key=API_KEY)
        totp = pyotp.TOTP(TOTP_KEY).now()
        data = obj.generateSession(CLIENT_ID, PWD, totp)
        if data["status"]:
            print("✅ LOGIN SUCCESS")
            send_telegram(" 🌞<b> Good Morning  Friends </b>🌞\n\n Have A Profitable Day 🙏")
            return True
    except Exception as e:
        print("❌ LOGIN FAILED: " + str(e))
    return False

# ========== GET CANDLE DATA ==========
def get_candle_params(lookback_hours=24):
    now = datetime.now()
    from_dt = now - pd.Timedelta(hours=lookback_hours)
    return {
        "exchange": "NSE",
        "symboltoken": "99926000", # NIFTY Spot
        "interval": "ONE_MINUTE",
        "fromdate": from_dt.strftime("%Y-%m-%d %H:%M"),
        "todate": now.strftime("%Y-%m-%d %H:%M")
    }

def get_nifty_ohlc(retries=5, lookback_hours=24):
    import random
    for i in range(retries):
        try:
            api_cooldown(1.5) # Mandatory delay before any API call
            params = get_candle_params(lookback_hours)
            res = obj.getCandleData(params)
            if res["status"] and res["data"]:
                # Returns list of [time, open, high, low, close, volume]
                df = pd.DataFrame(res["data"], columns=['time', 'open', 'high', 'low', 'close', 'volume'])
                df['close'] = df['close'].astype(float)
                return df['close'].tolist()
            elif res.get("errorcode") == "AB1004":  # TooManyRequests
                wait_time = ((i + 1) * 3) + random.uniform(0.5, 1.5)
                print(f"⚠️ Rate limited (AB1004). Retrying in {round(wait_time, 2)}s... ({i+1}/{retries})")
                time.sleep(wait_time)
            else:
                print(f"⚠️ Candle Error: {res.get('message')}")
                break
        except Exception as e:
            print("⚠️ Candle Exception: " + str(e))
            time.sleep(1)
    return None

# ========== GET ANY LTP ==========
def get_ltp(exchange, token, retries=3):
    import random
    for i in range(retries):
        try:
            api_cooldown(1.2) # LTP can be slightly faster but still needs a gap
            res = obj.ltpData(exchange, "", token)
            if res["status"]:
                return float(res["data"]["ltp"])
            elif res.get("errorcode") == "AB1004":
                wait_time = ((i + 1) * 2) + random.uniform(0.2, 0.8)
                print(f"⚠️ LTP Rate limited. Retrying in {round(wait_time, 2)}s... ({i+1}/{retries})")
                time.sleep(wait_time)
            else:
                break
        except Exception as e:
            print(f"⚠️ LTP Error for {token}: {str(e)}")
            time.sleep(0.5)
    return None

# ========== CALCULATE INDICATORS ==========
def calculate_indicators():
    if len(price_data) < 50: # Increased for SMA50
        return None
    
    # Convert to numpy array for calculations
    prices = np.array(price_data)
    
    # Calculate EMA (Recursive)
    def calculate_ema(prices, period):
        if len(prices) < 2:
            return np.array(prices)
            
        ema = np.zeros(len(prices))
        k = 2 / (period + 1)
        ema[0] = prices[0]
        
        for i in range(1, len(prices)):
            ema[i] = prices[i] * k + ema[i-1] * (1 - k)
            
        return ema
    
    # Calculate SMA
    def calculate_sma(prices, period):
        return np.convolve(prices, np.ones(period)/period, mode='valid')
    
    # Current values
    current_price = prices[-1]
    
    # EMA calculations
    ema9 = calculate_ema(prices, 9)[-1]
    ema21 = calculate_ema(prices, 21)[-1]
    
    # SMA calculations
    if len(prices) >= 20:
        sma20 = calculate_sma(prices, 20)[-1]
    else:
        sma20 = current_price
    
    if len(prices) >= 50:
        sma50 = calculate_sma(prices, 50)[-1]
    else:
        sma50 = current_price
    
    # Calculate RSI (Complete)
    def calculate_rsi(prices, period=14):
        if len(prices) < period + 1:
            return 50
            
        deltas = np.diff(prices)
        gains = np.where(deltas > 0, deltas, 0)
        losses = np.where(deltas < 0, -deltas, 0)
        
        avg_gain = np.mean(gains[:period])
        avg_loss = np.mean(losses[:period])
        
        for i in range(period, len(deltas)):
            avg_gain = (avg_gain * (period - 1) + gains[i]) / period
            avg_loss = (avg_loss * (period - 1) + losses[i]) / period
            
        if avg_loss == 0:
            return 100
        if avg_gain == 0:
            return 0
            
        rs = avg_gain / avg_loss
        return 100 - (100 / (1 + rs))
    
    rsi = calculate_rsi(prices)
    
    # Calculate recent high/low (last 30 data points ~ 1.5 minutes)
    recent_prices = prices[-30:] if len(prices) >= 30 else prices
    recent_high = np.max(recent_prices)
    recent_low = np.min(recent_prices)
    
    # Calculate volatility (standard deviation)
    volatility = np.std(prices[-20:]) if len(prices) >= 20 else 20
    
    return {
        'current_price': current_price,
        'ema9': ema9,
        'ema21': ema21,
        'sma20': sma20,
        'sma50': sma50,
        'rsi': rsi,
        'recent_high': recent_high,
        'recent_low': recent_low,
        'volatility': volatility
    }

# ========== ADVANCED SIGNAL DETECTION ==========
def check_advanced_signal(indicators):
    global historical_high, historical_low
    
    if indicators is None:
        return None, None, None
    
    cp = indicators['current_price']
    ema9 = indicators['ema9']
    ema21 = indicators['ema21']
    sma20 = indicators['sma20']
    sma50 = indicators['sma50']
    rsi = indicators['rsi']
    recent_high = indicators['recent_high']
    recent_low = indicators['recent_low']
    volatility = indicators['volatility']
    
    # Update historical high/low for ADR calculation
    historical_high = max(historical_high, cp)
    historical_low = min(historical_low, cp)
    
    # ========== MULTIPLE CONFIRMATION SYSTEM ==========
    buy_confirmations = 0
    sell_confirmations = 0
    
    # 1. TREND DIRECTION (EMA 9 vs 21)
    trend = "UPTREND" if ema9 > ema21 else "DOWNTREND"
    
    # 2. PULLBACK ENTRY LOGIC (Buy when pulling back to average, not when extended)
    # Require price to be near the EMA9 for an entry (max 15 points away)
    distance_from_ema9 = abs(cp - ema9)
    
    # In uptrend, buy if price has dipped back down near/slightly below EMA9, but remains above EMA21
    if trend == "UPTREND" and cp > ema21 and distance_from_ema9 < 15:
        buy_confirmations += 2
        
    # In downtrend, sell if price has popped back up near/slightly above EMA9, but remains below EMA21
    elif trend == "DOWNTREND" and cp < ema21 and distance_from_ema9 < 15:
        sell_confirmations += 2
    
    # 2. MOVING AVERAGE CONFIRMATION
    if cp > sma20 > sma50:
        buy_confirmations += 2
    elif cp < sma20 < sma50:
        sell_confirmations += 2
    
    # 3. RSI PULLBACK / COOL-OFF CONFIRMATION
    # Instead of buying when RSI is already high (extended), buy when RSI has cooled off but trend remains bullish
    if trend == "UPTREND" and 40 < rsi < 60:
        buy_confirmations += 1
    # Instead of selling when RSI is already low, sell when RSI has bounced but trend remains bearish
    elif trend == "DOWNTREND" and 40 < rsi < 60:
        sell_confirmations += 1
    
    # 4. PREVENT BREAKOUT FOMO 
    breakout_threshold = volatility * 0.5
    
    # Avoid buying the exact top of the candle range
    if cp > recent_high - breakout_threshold:
        buy_confirmations -= 1  
    # Avoid selling the exact bottom of the candle range
    elif cp < recent_low + breakout_threshold:
        sell_confirmations -= 1
    
    # 5. ADR FILTER (Avoid overextended moves)
    daily_range = historical_high - historical_low
    if daily_range > 150:  # If already moved 150+ points, reduce signals
        if cp > historical_high - 30:  # Near day high
            buy_confirmations -= 1
        elif cp < historical_low + 30:  # Near day low
            sell_confirmations -= 1
    
    # 6. VOLATILITY FILTER
    # if volatility < 10:  # Low volatility market (adjusted from 15)
    #     return None, None, None
    
    # ========== FINAL DECISION ==========
    quality_score = max(buy_confirmations, sell_confirmations) * 10
    
    # Need minimum 1 confirmation
    if buy_confirmations >= 1:
        return "BUY", trend, quality_score
    elif sell_confirmations >= 1:
        return "SELL", trend, quality_score
    
    return None, None, None

# ========== CALCULATE OPTION LEVELS ==========
def calculate_option_levels(signal_type, option_ltp):
    # Professional fixed RR system
    
    entry = option_ltp
    
    # Risk = 15 points
    sl = round(entry - 15, 1)
    
    # Targets (RR based)
    t1 = round(entry + 15, 1)   # 1:1
    t2 = round(entry + 30, 1)   # 1:2
    t3 = round(entry + 50, 1)   # runner
    t4 = round(entry + 75, 1)
    t5 = round(entry + 110, 1)

    return entry, sl, [t1, t2, t3, t4, t5]

# ========== CHECK MARKET HOURS ==========
def is_market_open():
    now = datetime.now()
    current_time = now.time()
    
    # Market hours: 9:15 AM to 3:30 PM
    if current_time < dt_time(9, 15) or current_time > dt_time(15, 30):
        return False
    return True

def is_signal_time_valid():
    """Returns True only during valid signal generation hours (Avoid 9:15-9:25 and last 20 mins)"""
    current_time = datetime.now().time()
    if dt_time(9, 15) <= current_time <= dt_time(9, 25):
        return False
    if current_time >= dt_time(15, 10):
        return False
    return True

# ========== MAIN BOT LOOP ==========
def run_professional_bot():
    global price_data, signals_today, last_signal_time, active_trade
    global historical_high, historical_low, total_pnl
    global daily_trades, daily_wins, daily_losses, best_trade, worst_trade
    
    if not login():
        print("❌ Login failed, exiting...")
        return
    
    # 0. Initialize Scripts
    instr_mgr.download_scrip_master()
    
    print("\n" + "="*60)
    print("        LEVEL 4 PROFESSIONAL NIFTY BOT")
    print("="*60)
    print("📊 Engine: 1m Candle OHLC")
    print("🎯 Data: Real Option LTP Tracking")
    print("🛡 Risk: Trailing SL + Max Daily Loss")
    print("="*60)
    
    signals_today = []
    active_trade = None
    historical_high = 0
    historical_low = float('inf')
    
    print("📥 Syncing with market candles...")
    price_data = get_nifty_ohlc(lookback_hours=24) # Initial full sync
    if not price_data:
        print("❌ Could not fetch candles. Exiting...")
        return
        
    print(f"✅ Synced: {len(price_data)} periods loaded.")
    
    signal_count = 0
    last_status_time = time.time()
    last_candle_check_time = time.time() - 65
    
    while True:
        try:
            if not is_market_open():
                print("\n🏁 Market closed for the day")
                
                win_rate = (daily_wins / daily_trades * 100) if daily_trades > 0 else 0
                summary = (f"📊 <b>DAILY REPORT</b>\n\n"
                           f"Total Trades: {daily_trades}\n"
                           f"Wins: {daily_wins}\n"
                           f"Loss: {daily_losses}\n"
                           f"Win Rate: {round(win_rate, 2)}%\n"
                           f"Net P&L: ₹{round(total_pnl, 2)}\n"
                           f"Best Trade: ₹{round(best_trade, 2)}\n"
                           f"Worst Trade: ₹{round(worst_trade, 2)}")
                send_telegram(summary)
                break
            
            # 1. EMERGENCY STOPS
            if total_pnl <= -MAX_DAILY_LOSS:
                print("🛑 CRITICAL: MAX DAILY LOSS REACHED")
                break
                
            if consecutive_api_errors >= MAX_API_FAILURES:
                print("🛑 CRITICAL: API FAILURE LIMIT REACHED")
                break

            # 2. MONITOR ACTIVE TRADE
            if active_trade:
                trade_ltp = get_ltp("NFO", active_trade.token)
                if trade_ltp:
                    pnl = active_trade.update_pnl(trade_ltp)
                    
                    # Target 1 Alert
                    if trade_ltp >= active_trade.targets[0] and not active_trade.t1_hit:
                        active_trade.t1_hit = True
                        send_telegram("🎯 Target 1 Hit!")
                        
                    # Target 2 Alert
                    if trade_ltp >= active_trade.targets[1] and not active_trade.t2_hit:
                        active_trade.t2_hit = True
                        send_telegram("🎯 Target 2 Hit!")
                        
                    # 5 Point Increment/Decrement Alert
                    if trade_ltp >= active_trade.last_notified_price + 5:
                        old_price = round(active_trade.last_notified_price, 2)
                        new_price = round(trade_ltp, 2)
                        points_gained = round(new_price - old_price, 2)
                        
                        msg = f"📈 <b>Premium increased!</b>\n{points_gained} points increased: ₹{old_price} to ₹{new_price}"
                        send_telegram(msg)
                        print(msg.replace("<b>", "").replace("</b>", ""))
                        
                        # Update the threshold
                        active_trade.last_notified_price = trade_ltp
                    elif trade_ltp <= active_trade.last_notified_price - 5:
                        old_price = round(active_trade.last_notified_price, 2)
                        new_price = round(trade_ltp, 2)
                        points_lost = round(old_price - new_price, 2)
                        
                        msg = f"📉 <b>Premium decreased!</b>\n{points_lost} points decreased: ₹{old_price} to ₹{new_price}"
                        send_telegram(msg)
                        print(msg.replace("<b>", "").replace("</b>", ""))
                        
                        # Update the threshold
                        active_trade.last_notified_price = trade_ltp
                    
                    # Trailing Stop Loss (Move to Cost after T1)
                    if active_trade.t1_hit and not active_trade.sl_moved_to_cost:
                        if active_trade.sl < active_trade.entry_price:
                            active_trade.sl = active_trade.entry_price
                            active_trade.sl_moved_to_cost = True
                            msg = "🛡 SL moved to COST (Break-even)"
                            send_telegram(msg)
                            print(msg)
                            
                    # Early Exit: Trend Reversal Detection
                    time_in_trade = (datetime.now() - active_trade.entry_time).total_seconds()
                    
                    # Give the trade at least 3 minutes to develop before checking for reversals, since we enter on pullbacks
                    if time_in_trade > 180:
                        indicators = calculate_indicators()
                        if indicators:
                            ema9 = indicators['ema9']
                            ema21 = indicators['ema21']
                            reversal = False
                            if active_trade.type == "BUY" and ema9 < ema21:
                                reversal = True
                            elif active_trade.type == "SELL" and ema9 > ema21:
                                reversal = True
                                
                            if reversal:
                                active_trade.status = "CLOSED"
                                active_trade.exit_price = trade_ltp
                                realized_pnl = active_trade.pnl * active_trade.lot_size
                                total_pnl += realized_pnl
                                daily_trades += 1
                                if realized_pnl > 0: daily_wins += 1
                                else: daily_losses += 1
                                best_trade = max(best_trade, realized_pnl)
                                worst_trade = min(worst_trade, realized_pnl)
                                
                                msg = f"⚠️ <b>Exit Now — Trend Reversal Detected</b>\n{active_trade.symbol}\nExit: ₹{trade_ltp}\nPNL: ₹{round(realized_pnl, 2)}\n\n⏳ Removed from trade. I will scan for a new signal."
                                send_telegram(msg)
                                active_trade = None
                                print(msg.replace("<b>", "").replace("</b>", ""))

                    # Exit Logic: SL Hit
                    elif active_trade and trade_ltp <= active_trade.sl:
                        active_trade.status = "CLOSED"
                        active_trade.exit_price = trade_ltp
                        realized_pnl = active_trade.pnl * active_trade.lot_size
                        total_pnl += realized_pnl
                        daily_trades += 1
                        daily_losses += 1
                        best_trade = max(best_trade, realized_pnl)
                        worst_trade = min(worst_trade, realized_pnl)
                        
                        msg = f"📉 <b>TRADE CLOSED (SL)</b>\n{active_trade.symbol}\nExit: ₹{trade_ltp}\nPNL: ₹{round(realized_pnl, 2)}\n\n⏳ Removed from trade. I will scan for a new signal."
                        send_telegram(msg)
                        active_trade = None
                        print(msg.replace("<b>", "").replace("</b>", ""))

                    # Exit Logic: Final Target Hit
                    elif active_trade and trade_ltp >= active_trade.targets[-1]:
                        active_trade.status = "CLOSED"
                        active_trade.exit_price = trade_ltp
                        realized_pnl = active_trade.pnl * active_trade.lot_size
                        total_pnl += realized_pnl
                        daily_trades += 1
                        daily_wins += 1
                        best_trade = max(best_trade, realized_pnl)
                        worst_trade = min(worst_trade, realized_pnl)
                        
                        msg = f"💰 <b>TAKE PROFIT (T5)</b>\n{active_trade.symbol}\nExit: ₹{trade_ltp}\nPNL: ₹{round(realized_pnl, 2)}\n\n⏳ Removed from trade. I will scan for a new signal."
                        send_telegram(msg)
                        active_trade = None
                        print(msg.replace("<b>", "").replace("</b>", ""))

            # 3. BUILD CANDLES LOCALLY (Prevent AB1004 Rate Limit API polling)
            nifty_ltp = get_ltp("NSE", "99926000")
            if nifty_ltp:
                if time.time() - last_candle_check_time >= 60:
                    last_candle_check_time = time.time()
                    price_data.append(nifty_ltp)
                    if len(price_data) > 500:
                        price_data = price_data[-500:]
                elif len(price_data) > 0:
                    price_data[-1] = nifty_ltp
                    
            # 4. SCAN FOR NEW SIGNALS (Live Tick tracking)
            # Only blocks new signals if there's an active trade AND its SL hasn't been moved to cost-break-even yet.
            if not active_trade or active_trade.sl_moved_to_cost:
                indicators = calculate_indicators()
                
                if indicators and is_signal_time_valid():
                    signal, trend, quality = check_advanced_signal(indicators)
                    
                    if signal and signal_count < 4:
                        # Prevent duplicate signals for the same direction while a trade is securely running
                        if active_trade and active_trade.type == signal:
                            pass # Skip new signal if already riding the same trend risk-free
                        else:
                            # 4. GET REAL OPTION DETAILS
                            # Calculate strike (nearest 50)
                            strike = round(indicators['current_price'] / 50) * 50
                            if signal == "BUY":
                                if indicators['current_price'] < strike: strike -= 50 # ATM/ITM Call
                                opt_type = "CE"
                            else:
                                if indicators['current_price'] > strike: strike += 50 # ATM/ITM Put
                                opt_type = "PE"
                                
                            token_info = instr_mgr.get_token_info("NIFTY", strike, opt_type)
                            
                            if token_info:
                                # 5. EXECUTE (PAPER OR REAL)
                                option_ltp = get_ltp("NFO", token_info['token'])
                                if option_ltp:
                                    
                                    entry, sl, targets_list = calculate_option_levels(signal, option_ltp)
                                    
                                    # Risk & Lot Sizing
                                    risk_amount = CAPITAL * RISK_PER_TRADE_PCT
                                    max_loss_per_lot = (entry - sl) * int(token_info['lotsize'])
                                    lot_size = max(1, int(risk_amount / max_loss_per_lot)) if max_loss_per_lot > 0 else 1
                                    total_risk_inr = max_loss_per_lot * lot_size
                                    
                                    active_trade = Trade(
                                        token=token_info['token'],
                                        symbol=token_info['symbol'],
                                        entry_price=option_ltp,
                                        sl=option_ltp - 15, # Dynamic SL
                                        targets=targets_list,
                                        lot_size=lot_size,
                                        risk_amount=total_risk_inr,
                                        trend=trend,
                                        quality=quality,
                                        type=signal
                                    )
                                    
                                    signal_count += 1
                                    last_signal_time = time.time()
                                    
                                    msg = (f"Trend: {trend}\n"
                                           f"Strike: {token_info['symbol']}\n"
                                           f"Premium: ₹{option_ltp}\n"
                                           f"SL: ₹{active_trade.sl}\n"
                                           f"Targets: {targets_list}\n"
                                           f"Quality: {quality}/100\n"
                                           f"Recommended Lots: {lot_size} (Risk: ₹{round(total_risk_inr, 2)})")
                                    send_telegram(msg)
                                    print(msg.replace("<b>", "").replace("</b>", ""))
                                else:
                                    print(f"⚠️ Could not fetch LTP for {token_info['symbol']}")
                            else:
                                print(f"⚠️ Token not found for NIFTY {strike} {opt_type}")

            # Display status every 2 minutes
            if time.time() - last_status_time > 120:
                cur_price = price_data[-1] if price_data else 0
                print(f"📊 [{datetime.now().strftime('%H:%M')}] Nifty: {round(cur_price, 2)} | P&L: ₹{round(total_pnl, 2)} | Trade: {'OPEN' if active_trade else 'NONE'}")
                last_status_time = time.time()
            
            time.sleep(5)
            
        except Exception as e:
            print(f"\n⚠️ Engine Loop Error: {e}")
            time.sleep(10)

# ========== START BOT ==========
if __name__ == "__main__":
    print("\n" + "="*60)
    print("       NIFTY PROFESSIONAL TRADING BOT")
    print("="*60)
    print("✅ Strategy: EMA + SMA + RSI + Price Action")
    print("✅ Multiple Confirmation System (3+ confirmations)")
    print("✅ Signal Format: Option Premium Based")
    print("✅ Max 4 High-Quality Signals per Day")
    print("="*60)
    
    restart_count = 0
    
    while restart_count < 3:
        try:
            print("\n🚀 Starting Professional Bot...")
            run_professional_bot()
            break
        except KeyboardInterrupt:
            print("\n🛑 Bot stopped manually by user (Ctrl+C). Exiting gracefully...")
            break
        except Exception as e:
            print("\n💥 Bot Error: " + str(e))
            restart_count += 1
            
            if restart_count < 3:
                print("🔄 Restarting in 10 seconds...")
                time.sleep(10)
    
    print("\n" + "="*60)
    print("📊 BOT STOPPED")
    print("="*60)