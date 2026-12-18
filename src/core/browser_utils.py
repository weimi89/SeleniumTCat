#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
瀏覽器初始化共用函式
"""

import sys
import os
import time
import tempfile
import shutil
import psutil
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import (
    WebDriverException,
    InvalidSessionIdException,
    NoSuchWindowException,
)
from webdriver_manager.chrome import ChromeDriverManager

# 導入 Windows 編碼處理工具
from ..utils.windows_encoding_utils import safe_print

# 追蹤所有建立的臨時 user-data-dir，供清理使用
_temp_user_data_dirs = []


# 本工具啟動的 ChromeDriver 會繼承此環境變數，清理遺留程序時以此認定歸屬；只看名稱會把同台主機上別的服務常駐的
# chromedriver 一併結束。ChromeDriver 啟動 Chrome 時會清掉環境變數，Chrome 與其 Helper 改由命令列的 selenium_chrome_ user-data-dir 認定
OWNER_ENV_MARKER = "SELENIUM_PLATFORM_BROWSER"


class BrowserDisconnectedError(Exception):
    """
    帳號流程結束時 ChromeDriver／Chrome 已中斷。

    此時的「失敗」「無資料」或「只下載到一部分」都不可信，多帳號管理器收到後要重建瀏覽器並重跑該帳號。
    """


def _is_browser_process(proc):
    """
    ChromeDriver 或 Chrome／Chromium（含 Helper 子程序），只依程序名稱判斷。

    不可比對整段命令列：名稱含 chrome 的一般程式（例如 chrome_worker.py）會被當成瀏覽器，
    往上追父程序時越過它，把其他作業仍在用的 chromedriver 誤判為遺留而結束。
    """
    try:
        name = proc.name().lower()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False
    if name.endswith(".exe"):
        name = name[:-4]
    return name.startswith(("chromedriver", "chrome", "chromium", "google chrome"))


def _is_leftover_from_dead_run(proc, current_user):
    """
    前次執行被中斷後遺留的本工具瀏覽器程序（帶 OWNER_ENV_MARKER 或本工具的 user-data-dir）：
    往上找第一個非瀏覽器的父程序，已不存在或已被系統收養（pid 1、systemd、launchd）才算遺留。

    父程序還活著代表是同台主機上另一個抓取作業（其他站台、另一支爬蟲）正在用的瀏覽器，絕不能動。
    """
    try:
        if proc.username() != current_user:
            return False
        if not _is_browser_process(proc):
            return False
        owned = "selenium_chrome_" in " ".join(proc.cmdline())
        if not owned:
            try:
                owned = OWNER_ENV_MARKER in proc.environ()
            except (psutil.AccessDenied, OSError):
                owned = False
        if not owned:
            return False
        node = proc
        for _ in range(16):
            parent = node.parent()
            if parent is None:
                return True
            if _is_browser_process(parent):
                node = parent
                continue
            return parent.pid == 1 or parent.name().lower() in ("systemd", "launchd", "init")
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False
    return False


def _cleanup_headless_chrome():
    """
    結束本程式啟動的 Chrome／ChromeDriver，以及前次執行中斷後遺留的孤兒程序。

    只認「本程序的子孫」與「已無父程序的遺留者」：同一台主機常有多個站台的抓取作業同時執行，
    依名稱一律砍掉會讓別的作業的 ChromeDriver 消失，對方隨即出現 HTTPConnectionPool 連線被拒。
    """
    try:
        me = psutil.Process()
        current_user = me.username()
        targets = {p.pid: p for p in me.children(recursive=True) if _is_browser_process(p)}
        for proc in psutil.process_iter():
            if proc.pid not in targets and proc.pid != me.pid and _is_leftover_from_dead_run(proc, current_user):
                targets[proc.pid] = proc

        procs = list(targets.values())
        for proc in procs:
            try:
                proc.terminate()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        _, alive = psutil.wait_procs(procs, timeout=3)
        for proc in alive:
            try:
                proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
    except Exception as e:
        # 清理失敗不應阻止主流程（新瀏覽器使用獨立的 user-data-dir，不會與殘留程序衝突）
        safe_print(f"⚠️ 進程清理時發生錯誤（可忽略）: {e}")


def cleanup_temp_user_data_dirs():
    """清理所有建立的臨時 user-data-dir 目錄"""
    global _temp_user_data_dirs
    for dir_path in _temp_user_data_dirs:
        try:
            if os.path.exists(dir_path):
                shutil.rmtree(dir_path, ignore_errors=True)
        except Exception:
            pass
    _temp_user_data_dirs.clear()


def init_chrome_browser(headless=False, download_dir=None, max_retries=3, retry_delay=2):
    """
    初始化 Chrome 瀏覽器（帶重試機制）

    Args:
        headless (bool): 是否使用無頭模式
        download_dir (str): 下載目錄路徑
        max_retries (int): 最大重試次數（預設 3）
        retry_delay (int): 基礎重試延遲秒數（實際延遲 = retry_delay * attempt）

    Returns:
        tuple: (driver, wait) WebDriver 實例和 WebDriverWait 實例

    重試邏輯：
    - 每次嘗試前：清理殘留 Chrome 進程 + 使用獨立 user-data-dir
    - 輪次 1：嘗試所有方法（CHROMEDRIVER_PATH → WebDriver Manager → 系統）
    - 輪次 2+：增加等待延遲後重試
    """
    global _temp_user_data_dirs

    safe_print("🚀 啟動瀏覽器...")

    # 偵測作業系統平台
    is_linux = sys.platform.startswith('linux')
    is_windows = sys.platform == "win32"
    is_macos = sys.platform == "darwin"

    # 從環境變數讀取 Chrome 路徑（跨平台設定）
    chrome_binary_path = os.getenv("CHROME_BINARY_PATH")

    # 初始化 Chrome 瀏覽器（帶重試機制）
    # 優先使用 WebDriver Manager 以確保版本相容性
    chromedriver_path = os.getenv("CHROMEDRIVER_PATH")
    all_errors = []  # 收集所有嘗試的錯誤

    # 由本程序啟動的 ChromeDriver 會繼承此標記；清理遺留程序時據此判斷歸屬
    os.environ[OWNER_ENV_MARKER] = "1"

    for attempt in range(1, max_retries + 1):
        driver = None
        attempt_errors = []

        # 每次嘗試前都清理殘留進程（包括第一次）
        if attempt == 1:
            safe_print("🧹 清理殘留的 Chrome/ChromeDriver 進程...")
        else:
            safe_print(f"\n🔄 第 {attempt}/{max_retries} 次重試...")
            safe_print("🧹 清理殘留的 Chrome/ChromeDriver 進程...")
        _cleanup_headless_chrome()

        if attempt > 1:
            delay = retry_delay * attempt
            safe_print(f"⏳ 等待 {delay} 秒後重試...")
            time.sleep(delay)

        # 為每次嘗試建立獨立的 user-data-dir，避免 profile lock 衝突
        temp_user_data_dir = tempfile.mkdtemp(prefix="selenium_chrome_")
        _temp_user_data_dirs.append(temp_user_data_dir)

        # 每次嘗試都重新建立 Chrome 選項（因為 user-data-dir 不同）
        chrome_options = Options()
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-dev-shm-usage")
        chrome_options.add_argument("--window-size=1280,720")

        # 使用獨立的 user-data-dir，避免 Chrome profile lock 衝突
        chrome_options.add_argument(f"--user-data-dir={temp_user_data_dir}")

        # 隱藏 Chrome 警告訊息
        chrome_options.add_argument("--disable-logging")
        chrome_options.add_argument("--log-level=3")
        chrome_options.add_argument("--silent")
        chrome_options.add_argument("--disable-extensions")
        chrome_options.add_argument("--disable-gpu-sandbox")
        chrome_options.add_argument("--remote-debugging-port=0")  # 隱藏 DevTools listening 訊息
        chrome_options.add_experimental_option("excludeSwitches", ["enable-logging"])
        chrome_options.add_experimental_option("useAutomationExtension", False)

        # 設定自動下載權限，避免下載多個檔案時的權限提示
        chrome_options.add_argument("--allow-running-insecure-content")
        chrome_options.add_argument("--disable-web-security")
        chrome_options.add_argument("--disable-features=TranslateUI")
        chrome_options.add_argument("--disable-iframes-during-prerender")

        # 跨平台穩定性選項
        chrome_options.add_argument("--disable-gpu")              # 防止 GPU 相關崩潰
        chrome_options.add_argument("--disable-hang-monitor")     # 防止未回應偵測導致終止
        chrome_options.add_argument("--disable-sync")             # 禁用 Chrome 同步
        chrome_options.add_argument("--disable-popup-blocking")   # 防止彈出窗口干擾
        chrome_options.add_argument("--no-first-run")             # 跳過首次運行設定
        chrome_options.add_argument("--disable-component-update") # 防止背景更新干擾

        # Linux/Ubuntu 環境專屬優化（降低記憶體和 CPU 使用）
        if is_linux:
            chrome_options.add_argument("--disable-features=VizDisplayCompositor")  # 節省記憶體 ~80MB
            chrome_options.add_argument("--disable-software-rasterizer")  # 節省 CPU ~15%
            # 排程/cron 環境穩定性選項（無 DISPLAY、無 dbus 時也能正常啟動）
            chrome_options.add_argument("--disable-crash-reporter")         # 防止 crash reporter 在 cron 中掛起
            chrome_options.add_argument("--disable-in-process-stack-traces")  # 減少排程環境中的開銷
            chrome_options.add_argument("--disable-background-networking")  # 禁用背景網路請求
            chrome_options.add_argument("--disable-default-apps")           # 禁用預設應用
            chrome_options.add_argument("--disable-renderer-backgrounding") # 防止 renderer 被節流
            chrome_options.add_argument("--disable-background-timer-throttling")  # 防止計時器被節流
            chrome_options.add_argument("--disable-backgrounding-occluded-windows")  # 防止被遮擋視窗降速
            chrome_options.add_argument("--disable-ipc-flooding-protection")  # 防止 IPC 保護機制干擾
            chrome_options.add_argument("--disable-setuid-sandbox")         # snap 環境需要
            if attempt == 1:
                safe_print("🐧 Ubuntu/Linux 環境偵測: 已套用記憶體優化 + 排程穩定性參數")
        else:
            # 非 Linux 環境也禁用 VizDisplayCompositor
            chrome_options.add_argument("--disable-features=VizDisplayCompositor")

        # 如果設定為無頭模式，添加 headless 參數
        if headless:
            # Chrome 109+ 使用新版 headless 模式，更穩定且功能更完整
            chrome_options.add_argument("--headless=new")
            if attempt == 1:
                safe_print("🔇 使用無頭模式（不顯示瀏覽器視窗）")
        else:
            if attempt == 1:
                safe_print("🖥️ 使用視窗模式（顯示瀏覽器）")

        # 設定 Chrome 路徑
        if chrome_binary_path:
            if os.path.exists(chrome_binary_path):
                chrome_options.binary_location = chrome_binary_path
                if attempt == 1:
                    safe_print(f"🌐 使用指定 Chrome 路徑: {chrome_binary_path}")
            else:
                if attempt == 1:
                    safe_print(f"⚠️ 警告: CHROME_BINARY_PATH 指定的路徑不存在: {chrome_binary_path}")
                    safe_print("   將嘗試使用系統預設 Chrome")
        else:
            if attempt == 1:
                safe_print("⚠️ 未設定 CHROME_BINARY_PATH 環境變數，使用系統預設 Chrome")

        # 設定下載路徑
        if download_dir:
            prefs = {
                "download.default_directory": str(download_dir),
                "download.prompt_for_download": False,
                "download.directory_upgrade": True,
                "safebrowsing.enabled": True,
                "profile.default_content_setting_values.automatic_downloads": 1,  # 允許多個檔案自動下載
                "profile.content_settings.exceptions.automatic_downloads.*.setting": 1,  # 允許自動下載
            }
            chrome_options.add_experimental_option("prefs", prefs)

        # 方法1: 嘗試使用 .env 中設定的 ChromeDriver 路徑
        if chromedriver_path and os.path.exists(chromedriver_path):
            try:
                service = Service(chromedriver_path)
                driver = webdriver.Chrome(service=service, options=chrome_options)
                safe_print(f"✅ 使用指定 ChromeDriver 啟動: {chromedriver_path}")
            except Exception as env_error:
                error_msg = f"指定 ChromeDriver: {env_error}"
                safe_print(f"⚠️ {error_msg}")
                attempt_errors.append(error_msg)

        # 方法2: 使用 WebDriver Manager（自動下載匹配版本的 ChromeDriver）
        if not driver:
            try:
                # 抑制 ChromeDriverManager 的輸出
                import logging
                logging.getLogger("WDM").setLevel(logging.WARNING)

                service = Service(ChromeDriverManager().install())
                driver = webdriver.Chrome(service=service, options=chrome_options)
                safe_print("✅ 使用 WebDriver Manager 啟動 Chrome（自動匹配版本）")
            except Exception as wdm_error:
                error_msg = f"WebDriver Manager: {wdm_error}"
                safe_print(f"⚠️ {error_msg}")
                attempt_errors.append(error_msg)

        # 方法3: 最後嘗試使用系統 ChromeDriver（可能有版本不匹配問題）
        if not driver:
            try:
                # 配置 Chrome Service 來隱藏輸出
                if sys.platform == "win32":
                    # Windows 上重導向 Chrome 輸出到 null
                    service = Service()
                    service.creation_flags = 0x08000000  # CREATE_NO_WINDOW
                else:
                    # Linux/macOS 使用 devnull
                    service = Service(log_path=os.devnull)

                driver = webdriver.Chrome(service=service, options=chrome_options)
                safe_print("✅ 使用系統 ChromeDriver 啟動")
            except Exception as system_error:
                error_msg = f"系統 ChromeDriver: {system_error}"
                safe_print(f"⚠️ {error_msg}")
                attempt_errors.append(error_msg)

        # 如果成功啟動，設定超時並返回 driver 和 wait
        if driver:
            # 設定 WebDriver 超時，防止 Chrome 無限期掛起後崩潰
            driver.set_page_load_timeout(60)   # 頁面載入超時 60 秒
            driver.set_script_timeout(30)      # 腳本執行超時 30 秒

            wait = WebDriverWait(driver, 10)
            safe_print("✅ 瀏覽器初始化完成")
            return driver, wait

        # 本次失敗，清理剛建立的臨時目錄
        try:
            if os.path.exists(temp_user_data_dir):
                shutil.rmtree(temp_user_data_dir, ignore_errors=True)
                _temp_user_data_dirs.remove(temp_user_data_dir)
        except (ValueError, Exception):
            pass

        # 記錄本次嘗試的錯誤
        all_errors.append(f"嘗試 {attempt}: {'; '.join(attempt_errors)}")

    # 所有重試都失敗，輸出詳細診斷資訊
    safe_print("\n" + "=" * 60)
    safe_print("❌ 所有 Chrome 啟動嘗試都失敗了！")
    safe_print("=" * 60)
    safe_print("\n📋 錯誤摘要:")
    for error in all_errors:
        safe_print(f"   • {error}")
    safe_print("")

    # 如果所有方法都失敗，拋出錯誤（平台特定的故障排除訊息）
    error_occurred = True
    if error_occurred:
        error_msg = "❌ 所有 Chrome 啟動方法都失敗了！請檢查 Chrome 安裝或環境設定"
        safe_print(error_msg)
        safe_print("\n請依據您的作業系統檢查以下項目:\n")

        if is_linux:
            # Ubuntu/Linux 特定的故障排除步驟
            print("🐧 Ubuntu/Linux 解決方案:")
            print("   1. 安裝 Chromium 和 ChromeDriver:")
            print("      sudo apt update")
            print("      sudo apt install -y chromium-browser chromium-chromedriver")
            print("")
            print("   2. 驗證安裝:")
            print("      chromium-browser --version")
            print("      chromedriver --version")
            print("")
            print("   3. 設定 .env 檔案:")
            print('      CHROME_BINARY_PATH="/usr/bin/chromium-browser"')
            print('      CHROMEDRIVER_PATH="/usr/bin/chromedriver"')
            print("")
            print("   4. 檢查執行權限:")
            print("      ls -la /usr/bin/chromium-browser")
            print("      ls -la /usr/bin/chromedriver")
            print("")
            print("   5. 使用快速部署腳本:")
            print("      bash scripts/ubuntu_quick_setup.sh")
            print("")
            print("   📖 完整指南: docs/technical/ubuntu-deployment-guide.md")

        elif is_windows:
            # Windows 特定的故障排除步驟
            print("🪟 Windows 解決方案:")
            print("   1. 確認已安裝 Google Chrome 瀏覽器")
            print("      預設路徑: C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe")
            print("")
            print("   2. 下載 ChromeDriver:")
            print("      https://chromedriver.chromium.org/downloads")
            print("")
            print("   3. 設定 .env 檔案:")
            print('      CHROME_BINARY_PATH="C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"')
            print('      CHROMEDRIVER_PATH="C:\\path\\to\\chromedriver.exe"')
            print("")
            print("   4. 或將 ChromeDriver.exe 放入系統 PATH")

        elif is_macos:
            # macOS 特定的故障排除步驟
            print("🍎 macOS 解決方案:")
            print("   1. 確認已安裝 Google Chrome")
            print("      應用程式 > Google Chrome.app")
            print("")
            print("   2. 使用 Homebrew 安裝 ChromeDriver:")
            print("      brew install chromedriver")
            print("")
            print("   3. 設定 .env 檔案:")
            print('      CHROME_BINARY_PATH="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"')
            print('      CHROMEDRIVER_PATH="/usr/local/bin/chromedriver"')

        else:
            # 未知平台
            print("❓ 未知平台 - 通用解決方案:")
            print("   1. 確認已安裝 Chrome 或 Chromium 瀏覽器")
            print("   2. 下載對應的 ChromeDriver")
            print("   3. 設定 .env 檔案中的路徑")

        error_msg = f"❌ 所有 Chrome 啟動方法都失敗了（共嘗試 {max_retries} 輪）！請檢查 Chrome 安裝或環境設定"
        raise RuntimeError(error_msg)


def check_browser_health(driver):
    """
    檢查 Chrome 瀏覽器是否仍然存活且可回應

    使用輕量操作（current_url + title）偵測瀏覽器狀態，
    區分瀏覽器崩潰與一般操作錯誤。

    Args:
        driver: WebDriver 實例

    Returns:
        tuple: (is_alive: bool, error_msg: str 或 None)
    """
    if driver is None:
        return False, "driver 為 None"

    try:
        _ = driver.current_url
        _ = driver.title
        return True, None
    except (InvalidSessionIdException, NoSuchWindowException) as e:
        return False, f"瀏覽器 session 已失效: {e}"
    except WebDriverException as e:
        error_str = str(e).lower()
        # 這些訊息代表瀏覽器真的死了
        crash_indicators = [
            "no such window",
            "no such session",
            "session not created",
            "chrome not reachable",
            "unable to connect",
            "target window already closed",
            "disconnected",
        ]
        if any(indicator in error_str for indicator in crash_indicators):
            return False, f"瀏覽器已崩潰: {e}"
        # 其他 WebDriverException 可能是暫時性的
        return True, None
    except Exception as e:
        return False, f"未知錯誤: {e}"
