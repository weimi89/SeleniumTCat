#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
多帳號管理器共用模組
"""

import os
import sys
import json
import time
import logging
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv

from ..utils.windows_encoding_utils import safe_print
from ..utils.discord_notifier import DiscordNotifier
from ..utils.email_notifier import EmailNotifier
from .browser_utils import (
    BrowserDisconnectedError,
    _cleanup_headless_chrome,
    check_browser_health,
    cleanup_temp_user_data_dirs,
    init_chrome_browser,
)


def _merge_downloads(*groups):
    """
    合併多次嘗試的下載清單，以檔名去重、保留最後一次的路徑。

    檔名含帳號與單據識別，同名即同一份檔案；重試期間檔案可能已從工作目錄移到完成目錄，
    以完整路徑去重會把同一份檔案算兩次，且留下已不存在的舊路徑。
    """
    merged = {}
    for group in groups:
        for item in group or []:
            merged.pop(Path(str(item)).name, None)
            merged[Path(str(item)).name] = item
    return list(merged.values())


def _setup_file_logger(function_name):
    """
    設定檔案日誌記錄器，將 stdout/stderr 同時輸出到日誌檔

    Args:
        function_name: 功能名稱，用於日誌檔命名

    Returns:
        tuple: (log_file_path, original_stdout, original_stderr, tee_stdout, tee_stderr)
    """
    logs_dir = Path("logs")
    logs_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = logs_dir / f"{timestamp}_{function_name}.log"

    class TeeWriter:
        """同時輸出到原始 stdout/stderr 和日誌檔"""
        def __init__(self, original, log_fh):
            self.original = original
            self.log_fh = log_fh

        def write(self, data):
            self.original.write(data)
            try:
                self.log_fh.write(data)
                self.log_fh.flush()
            except Exception:
                pass

        def flush(self):
            self.original.flush()
            try:
                self.log_fh.flush()
            except Exception:
                pass

        @property
        def encoding(self):
            return getattr(self.original, 'encoding', 'utf-8')

    log_fh = open(log_file, "w", encoding="utf-8")
    original_stdout = sys.stdout
    original_stderr = sys.stderr
    tee_stdout = TeeWriter(original_stdout, log_fh)
    tee_stderr = TeeWriter(original_stderr, log_fh)
    sys.stdout = tee_stdout
    sys.stderr = tee_stderr

    return log_file, original_stdout, original_stderr, log_fh


class MultiAccountManager:
    """多帳號管理器"""

    # Scraper 類別名稱對應中文功能名稱
    SCRAPER_NAMES = {
        "PaymentScraper": "貨到付款匯款明細",
        "FreightScraper": "運費對帳單",
        "UnpaidScraper": "交易明細表",
    }

    def __init__(self, config_file="accounts.json"):
        # 載入環境變數
        load_dotenv()

        self.config_file = config_file
        self.load_config()

        # 執行時間統計
        self.total_start_time = None
        self.total_end_time = None
        self.total_execution_minutes = 0

        # 當前執行的功能名稱
        self.current_function_name = None

        # Discord 通知器
        self.discord_notifier = DiscordNotifier()

        # Email 通知器
        self.email_notifier = EmailNotifier()

    def load_config(self):
        """載入設定檔"""
        if not os.path.exists(self.config_file):
            raise FileNotFoundError(
                f"⛔ 設定檔 '{self.config_file}' 不存在！\n"
                "📝 請建立 accounts.json 檔案，格式為帳號陣列\n"
                "範例: [{\"username\": \"...\", \"password\": \"...\", \"enabled\": true}]"
            )

        try:
            with open(self.config_file, "r", encoding="utf-8") as f:
                config = json.load(f)

            # 檢測舊格式（dict 且包含 accounts 或 settings）
            if isinstance(config, dict):
                safe_print("⚠️  警告: 檢測到舊的配置格式")
                safe_print("請將 accounts.json 改為純陣列格式，並移除 settings 設定")
                safe_print("範例: [{\"username\": \"...\", \"password\": \"...\", \"enabled\": true}]")
                safe_print("環境設定請改用 .env 檔案 (HEADLESS, PAYMENT_DOWNLOAD_WORK_DIR 等)")
                safe_print("詳細說明: README.md#配置遷移")
                safe_print("")

                # 嘗試自動提取 accounts 陣列（但仍警告）
                if "accounts" in config:
                    self.config = config["accounts"]
                    safe_print("✅ 暫時相容舊格式: 已自動提取 accounts 陣列")
                else:
                    raise ValueError("舊格式配置但沒有 'accounts' 欄位")

                # 檢查並警告舊的 settings
                if "settings" in config:
                    old_settings = config["settings"]
                    safe_print("⚠️  舊的 settings 設定將被忽略，請改用 .env 檔案:")
                    if "headless" in old_settings:
                        safe_print(f"   - HEADLESS={str(old_settings['headless']).lower()}")
                    if "download_base_dir" in old_settings:
                        safe_print(f"   - PAYMENT_DOWNLOAD_WORK_DIR={old_settings['download_base_dir']}")
                        safe_print(f"   - FREIGHT_DOWNLOAD_WORK_DIR={old_settings['download_base_dir']}")
                        safe_print(f"   - UNPAID_DOWNLOAD_WORK_DIR={old_settings['download_base_dir']}")
                    safe_print("")
            else:
                # 新格式（陣列）
                self.config = config

            if not self.config:
                raise ValueError("⛔ 設定檔中沒有找到帳號資訊！")

            safe_print(f"✅ 已載入設定檔: {self.config_file}")

        except json.JSONDecodeError as e:
            raise ValueError(f"⛔ 設定檔格式錯誤: {e}")
        except Exception as e:
            raise RuntimeError(f"⛔ 載入設定檔失敗: {e}")

    def get_enabled_accounts(self):
        """取得啟用的帳號列表"""
        return [acc for acc in self.config if acc.get("enabled", True)]

    def _create_shared_browser(self, headless):
        """
        建立共享瀏覽器實例

        Args:
            headless: 是否使用無頭模式（None 表示從環境變數讀取）

        Returns:
            tuple: (driver, wait)
        """
        safe_print("🚀 建立共享瀏覽器...")

        # 解析 headless 設定
        if headless is not None:
            use_headless = headless
        else:
            use_headless = os.getenv("HEADLESS", "true").lower() == "true"

        driver, wait = init_chrome_browser(headless=use_headless, download_dir=None)
        safe_print("✅ 共享瀏覽器建立完成")
        return (driver, wait)

    def run_all_accounts(self, scraper_class, headless_override=None, progress_callback=None, **scraper_kwargs):
        """
        執行所有啟用的帳號

        Args:
            scraper_class: 要使用的抓取器類別 (例如 PaymentScraper)
            headless_override: 覆寫無頭模式設定
            progress_callback: 進度回呼函數
            **scraper_kwargs: 額外的 scraper 參數 (例如 period_number, start_date, end_date)
        """
        # 開始總執行時間計時
        self.total_start_time = datetime.now()

        # 設定檔案日誌（功能名稱用於命名）
        scraper_class_name = scraper_class.__name__
        function_name_for_log = self.SCRAPER_NAMES.get(scraper_class_name, scraper_class_name)
        log_file, original_stdout, original_stderr, log_fh = _setup_file_logger(function_name_for_log)
        safe_print(f"📝 執行日誌: {log_file}")

        try:
            return self._run_all_accounts_inner(scraper_class, headless_override, progress_callback, **scraper_kwargs)
        finally:
            # 還原 stdout/stderr 並關閉日誌檔
            sys.stdout = original_stdout
            sys.stderr = original_stderr
            try:
                log_fh.close()
            except Exception:
                pass

    def _run_all_accounts_inner(self, scraper_class, headless_override=None, progress_callback=None, **scraper_kwargs):
        """run_all_accounts 的內部實作（包裹在日誌系統中）"""
        safe_print(f"⏱️ 總執行開始時間: {self.total_start_time.strftime('%Y-%m-%d %H:%M:%S')}")

        # 記錄當前執行的功能名稱
        scraper_class_name = scraper_class.__name__
        self.current_function_name = self.SCRAPER_NAMES.get(scraper_class_name, scraper_class_name)

        enabled_accounts = self.get_enabled_accounts()
        accounts = [acc for acc in enabled_accounts if scraper_class.supports_account(acc["username"])]
        unsupported = [acc["username"] for acc in enabled_accounts if acc not in accounts]
        results = []

        if unsupported:
            safe_print(f"⏭️ 以下帳號沒有【{self.current_function_name}】服務，不執行: {', '.join(unsupported)}")
            if not accounts:
                safe_print("ℹ️ 沒有需要執行的帳號")
                return results

        # 顯示全域設定（只顯示一次）
        if headless_override is not None:
            use_headless = headless_override
            headless_source = f"命令列參數: {use_headless}"
        else:
            use_headless = None
            env_headless = os.getenv("HEADLESS", "true").lower()
            headless_source = f"環境變數: {env_headless}"

        # 組合全域參數訊息
        global_params = []
        if "days" in scraper_kwargs and scraper_kwargs["days"] is not None:
            global_params.append(f"查詢範圍: 前 {scraper_kwargs['days']} 天")
        if "period_number" in scraper_kwargs and scraper_kwargs["period_number"] is not None:
            global_params.append(f"查詢期數: {scraper_kwargs['period_number']} 期")
        if scraper_kwargs.get("start_date") and scraper_kwargs.get("end_date"):
            global_params.append(f"日期範圍: {scraper_kwargs['start_date']} - {scraper_kwargs['end_date']}")

        if progress_callback:
            progress_callback(f"🚀 開始執行【{self.current_function_name}】(共 {len(accounts)} 個帳號)")
        else:
            print("\n" + "=" * 80)
            safe_print(f"🚀 開始執行【{self.current_function_name}】(共 {len(accounts)} 個帳號)")
            safe_print(f"🔧 Headless 模式: {headless_source}")
            for param in global_params:
                safe_print(f"📅 {param}")
            print("=" * 80)

        max_account_retries = 2  # 每個帳號最多重試 2 次（共 3 次嘗試）

        # ==================== 共享瀏覽器模式 ====================
        # 建立一個 Chrome 實例，所有帳號共用，減少開關瀏覽器的不穩定因素
        shared_browser = None  # (driver, wait) tuple 或 None
        if len(accounts) > 1:
            try:
                shared_browser = self._create_shared_browser(use_headless)
            except Exception as e:
                safe_print(f"⚠️ 共享瀏覽器建立失敗，退回逐帳號模式: {e}")
                shared_browser = None

        for i, account in enumerate(accounts, 1):
            username = account["username"]
            password = account["password"]

            progress_msg = f"📊 [{i}/{len(accounts)}] 處理帳號: {username}"
            if progress_callback:
                progress_callback(progress_msg)
            else:
                print(f"\n{progress_msg}")
                print("-" * 50)

            # 共享模式：帳號切換前檢查瀏覽器健康
            if shared_browser and i > 1:
                alive, error_msg = check_browser_health(shared_browser[0])
                if not alive:
                    safe_print(f"💀 共享瀏覽器已失效: {error_msg}，重建中...")
                    _cleanup_headless_chrome()
                    cleanup_temp_user_data_dirs()
                    time.sleep(2)
                    try:
                        shared_browser = self._create_shared_browser(use_headless)
                    except Exception as e:
                        safe_print(f"⚠️ 共享瀏覽器重建失敗，退回逐帳號模式: {e}")
                        shared_browser = None

                # 批次冷卻：每 5 個帳號等待，讓系統釋放資源
                if (i - 1) % 5 == 0:
                    safe_print("🧊 批次冷卻：等待 3 秒...")
                    time.sleep(3)

            # 準備 scraper 基本參數
            scraper_init_kwargs = {
                "username": username,
                "password": password,
                "headless": use_headless,
                "quiet_init": True,  # 全域設定已在上方顯示，抑制重複訊息
                "shared_driver": shared_browser,
            }

            # 合併額外的 scraper 參數
            scraper_init_kwargs.update(scraper_kwargs)

            # 瀏覽器中斷前已下載的檔案已在磁碟上；重試後不論成敗都要列入結果，否則報表與通知會少算
            salvaged_downloads = []

            # 帳號執行（含連線錯誤重試）
            for retry in range(max_account_retries + 1):
                scraper = None
                try:
                    scraper = scraper_class(**scraper_init_kwargs)

                    # 共享模式：非首帳號需要先重置瀏覽器（清 cookie → 導航登入頁）
                    if shared_browser and i > 1:
                        scraper.reset_for_new_account(username, password)
                        # 重置時可能已重建瀏覽器，舊的已關閉；不同步的話帳號失敗後管理器仍拿著舊的
                        shared_browser = scraper._shared_driver
                        scraper_init_kwargs["shared_driver"] = shared_browser

                    result = scraper.run_full_process()

                    if scraper.browser_lost:
                        salvaged_downloads.extend(result.get("downloads") or [])
                        reason = result.get("error") or result.get("message") or "流程結束時瀏覽器已無回應"
                        raise BrowserDisconnectedError(f"瀏覽器連線中斷: {reason}")

                    if salvaged_downloads:
                        result["downloads"] = _merge_downloads(salvaged_downloads, result.get("downloads"))

                    # 更新共享瀏覽器引用（可能在操作中被重建）
                    if shared_browser and scraper._shared_driver:
                        shared_browser = scraper._shared_driver

                    # 將時間統計添加到結果中
                    execution_summary = scraper.get_execution_summary()
                    result.update(execution_summary)

                    results.append(result)
                    break  # 成功則跳出重試迴圈

                except Exception as e:
                    error_str = str(e)
                    # 流程中可能已重建瀏覽器，同步最新引用（重試會另行重建，不重試時下一個帳號要用到）
                    if shared_browser and scraper is not None and scraper._shared_driver:
                        shared_browser = scraper._shared_driver
                        scraper_init_kwargs["shared_driver"] = shared_browser
                    is_connection_error = any(kw in error_str for kw in [
                        'RemoteDisconnected', 'Connection aborted',
                        'ConnectionResetError', 'MaxRetryError',
                        'ConnectionRefusedError', 'NewConnectionError', 'Max retries exceeded',
                    ])
                    is_chrome_startup_error = '所有 Chrome 啟動方法都失敗了' in error_str
                    # 新增：WebDriver 特定異常也視為可重試
                    is_browser_crash = isinstance(e, BrowserDisconnectedError) or any(kw in error_str for kw in [
                        'WebDriverException', 'InvalidSessionIdException',
                        'NoSuchWindowException', 'no such session',
                        'chrome not reachable', 'session not created',
                    ])
                    is_retryable = is_connection_error or is_chrome_startup_error or is_browser_crash

                    if is_retryable and retry < max_account_retries:
                        retry_delay = 8 * (retry + 1) if is_chrome_startup_error else 5 * (retry + 1)
                        if is_browser_crash:
                            error_type = "瀏覽器崩潰"
                        elif is_chrome_startup_error:
                            error_type = "Chrome 啟動失敗"
                        else:
                            error_type = "連線中斷"
                        safe_print(f"⚠️ 帳號 {username} {error_type} (第 {retry + 1} 次)，{retry_delay} 秒後重試...")
                        safe_print(f"   錯誤: {error_str[:100]}")

                        # 瀏覽器崩潰時重建共享瀏覽器
                        if shared_browser and (is_browser_crash or is_connection_error):
                            _cleanup_headless_chrome()
                            cleanup_temp_user_data_dirs()
                            time.sleep(retry_delay)
                            try:
                                shared_browser = self._create_shared_browser(use_headless)
                                scraper_init_kwargs["shared_driver"] = shared_browser
                            except Exception:
                                safe_print("⚠️ 共享瀏覽器重建失敗，退回逐帳號模式")
                                shared_browser = None
                                scraper_init_kwargs["shared_driver"] = None
                        else:
                            _cleanup_headless_chrome()
                            cleanup_temp_user_data_dirs()
                            time.sleep(retry_delay)
                        continue
                    else:
                        # 不可重試錯誤或重試用盡，記錄失敗
                        if is_retryable and retry >= max_account_retries:
                            safe_print(f"💥 帳號 {username} 重試 {max_account_retries} 次後仍失敗: {e}")
                        else:
                            safe_print(f"💥 帳號 {username} 處理失敗: {e}")
                        results.append({
                            "success": False,
                            "username": username,
                            "error": error_str,
                            "downloads": _merge_downloads(salvaged_downloads),
                        })
                        break

            # 帳號間隔等待 (保留此處固定等待)
            # 原因: 避免連續請求過於頻繁導致伺服器限制或封鎖
            # 此等待是有意的速率限制 (rate limiting)，不應優化移除
            if i < len(accounts):
                safe_print("⏳ 等待 3 秒後處理下一個帳號...")
                time.sleep(3)

        # 清理共享瀏覽器
        if shared_browser:
            safe_print("🔚 關閉共享瀏覽器...")
            try:
                shared_browser[0].quit()
            except Exception:
                pass
            _cleanup_headless_chrome()
            cleanup_temp_user_data_dirs()

        # 結束總執行時間計時
        self.total_end_time = datetime.now()
        if self.total_start_time:
            total_duration = self.total_end_time - self.total_start_time
            self.total_execution_minutes = total_duration.total_seconds() / 60
            safe_print(f"⏱️ 總執行結束時間: {self.total_end_time.strftime('%Y-%m-%d %H:%M:%S')}")
            safe_print(f"📊 總執行時長: {self.total_execution_minutes:.2f} 分鐘")

        # 生成總報告
        self.generate_summary_report(results)
        return results

    def generate_summary_report(self, results):
        """生成總體執行報告"""
        print("\n" + "=" * 80)
        function_name = self.current_function_name or "多帳號執行"
        safe_print(f"📋 【{function_name}】總結報告")
        print("=" * 80)

        successful_accounts = [r for r in results if r["success"]]
        failed_accounts = [r for r in results if not r["success"]]
        security_warning_accounts = [r for r in failed_accounts if r.get("error_type") == "security_warning"]
        other_failed_accounts = [r for r in failed_accounts if r.get("error_type") != "security_warning"]
        total_downloads = sum(len(r["downloads"]) for r in results)

        safe_print(f"📊 執行統計:")
        print(f"   總帳號數: {len(results)}")
        print(f"   成功帳號: {len(successful_accounts)}")
        print(f"   失敗帳號: {len(other_failed_accounts)}")
        if security_warning_accounts:
            print(f"   密碼安全警告: {len(security_warning_accounts)}")
        print(f"   總下載檔案: {total_downloads}")
        if hasattr(self, "total_execution_minutes") and self.total_execution_minutes > 0:
            print(f"   總執行時長: {self.total_execution_minutes:.2f} 分鐘")

        if successful_accounts:
            safe_print(f"\n✅ 成功帳號詳情:")
            for result in successful_accounts:
                username = result["username"]
                download_count = len(result["downloads"])
                duration_minutes = result.get("duration_minutes", 0)

                if not download_count and result.get("message"):
                    safe_print(f"   🔸 {username}: {result['message']} (執行時間: {duration_minutes:.2f} 分鐘)")
                else:
                    safe_print(
                        f"   🔸 {username}: 成功下載 {download_count} 個檔案 (執行時間: {duration_minutes:.2f} 分鐘)"
                    )

                # 顯示期間詳細資訊（如果有的話）
                period_details = result.get("period_details", [])
                if period_details:
                    safe_print(f"      📅 期間詳情:")
                    for detail in period_details:
                        period = detail["period"]
                        start_date = detail["start_date"]
                        end_date = detail["end_date"]
                        status = detail["status"]
                        file_count = len(detail["files"])

                        if status == "success":
                            safe_print(
                                f"         第 {period} 期 ({start_date}-{end_date}): ✅ 成功下載 {file_count} 個檔案"
                            )
                        elif status == "no_records":
                            safe_print(f"         第 {period} 期 ({start_date}-{end_date}): ⚠️ 無交易記錄")
                        elif status == "search_failed":
                            safe_print(f"         第 {period} 期 ({start_date}-{end_date}): ❌ 搜尋失敗")
                        elif status == "download_failed":
                            safe_print(f"         第 {period} 期 ({start_date}-{end_date}): ❌ 下載失敗")
                        elif status == "download_timeout":
                            safe_print(f"         第 {period} 期 ({start_date}-{end_date}): ⏰ 下載超時")
                        else:
                            error_msg = detail.get("error", "未知錯誤")
                            safe_print(f"         第 {period} 期 ({start_date}-{end_date}): ❌ {error_msg}")

        if security_warning_accounts:
            safe_print(f"\n🚨 密碼安全警告帳號詳情:")
            for result in security_warning_accounts:
                username = result["username"]
                duration_minutes = result.get("duration_minutes", 0)
                safe_print(f"   🔸 {username}: 需要更新密碼才能繼續使用 (執行時間: {duration_minutes:.2f} 分鐘)")

        if other_failed_accounts:
            safe_print(f"\n❌ 失敗帳號詳情:")
            for result in other_failed_accounts:
                username = result["username"]
                error = result.get("error", "未知錯誤")
                duration_minutes = result.get("duration_minutes", 0)
                partial = f"，已下載 {len(result['downloads'])} 個檔案" if result.get("downloads") else ""
                safe_print(f"   🔸 {username}: {error} (執行時間: {duration_minutes:.2f} 分鐘{partial})")

        # 保存詳細報告
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        report_filename = f"{timestamp}.json"
        report_file = Path("reports") / report_filename

        # 確保 reports 目錄存在
        report_file.parent.mkdir(parents=True, exist_ok=True)

        # 清理結果中的不可序列化物件
        clean_results = []
        for result in results:
            clean_result = {
                "success": result["success"],
                "username": result["username"],
                "downloads": result["downloads"],
                "records": len(result.get("records", [])) if result.get("records") else 0,
                "duration_minutes": result.get("duration_minutes", 0),
                "start_time": result.get("start_time"),
                "end_time": result.get("end_time"),
            }
            if "error" in result:
                clean_result["error"] = result["error"]
            if "error_type" in result:
                clean_result["error_type"] = result["error_type"]
            if "message" in result:
                clean_result["message"] = result["message"]
            clean_results.append(clean_result)

        with open(report_file, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "function_name": self.current_function_name or "未知功能",
                    "execution_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "total_start_time": (
                        self.total_start_time.strftime("%Y-%m-%d %H:%M:%S") if self.total_start_time else None
                    ),
                    "total_end_time": (
                        self.total_end_time.strftime("%Y-%m-%d %H:%M:%S") if self.total_end_time else None
                    ),
                    "total_execution_minutes": (
                        round(self.total_execution_minutes, 2) if hasattr(self, "total_execution_minutes") else 0
                    ),
                    "total_accounts": len(results),
                    "successful_accounts": len(successful_accounts),
                    "failed_accounts": len(other_failed_accounts),
                    "security_warning_accounts": len(security_warning_accounts),
                    "total_downloads": total_downloads,
                    "details": clean_results,
                },
                f,
                ensure_ascii=False,
                indent=2,
            )

        safe_print(f"\n💾 詳細報告已保存: {report_file}")

        # 收集所有下載的檔案清單（供 Discord 和 Email 通知使用）
        # 失敗帳號在失敗前下載的檔案也在磁碟上，要列出，否則與總下載數不一致
        all_downloaded_files = []
        for result in results:
            username = result.get("username", "")
            for file_path in result.get("downloads", []):
                # 只取檔名，不要完整路徑
                filename = Path(file_path).name if file_path else ""
                if filename:
                    all_downloaded_files.append({"username": username, "filename": filename})

        # 發送 Discord 通知
        if self.discord_notifier.is_enabled():
            safe_print("\n📢 正在發送 Discord 通知...")

            # 發送執行摘要
            self.discord_notifier.send_execution_summary(
                function_name=self.current_function_name or "未知功能",
                total_accounts=len(results),
                successful_accounts=len(successful_accounts),
                failed_accounts=len(other_failed_accounts),
                security_warning_accounts=len(security_warning_accounts),
                total_downloads=total_downloads,
                total_execution_minutes=self.total_execution_minutes if hasattr(self, "total_execution_minutes") else 0,
                downloaded_files=all_downloaded_files,
            )

            # 如果有密碼安全警告，額外發送詳細通知
            if security_warning_accounts:
                self.discord_notifier.send_security_warning_notification(
                    function_name=self.current_function_name or "未知功能",
                    security_warning_accounts=security_warning_accounts,
                )

        # 發送 Email 通知
        if self.email_notifier.is_enabled():
            safe_print("\n📧 正在發送 Email 通知...")

            # 組合失敗帳號詳情
            failed_accounts_details = [
                {"username": r["username"], "error": r.get("error", "未知錯誤")}
                for r in other_failed_accounts
            ]

            # 組合執行帳號清單
            executed_accounts = [r["username"] for r in results]

            # 組合無需下載帳號清單（成功但無檔案下載的帳號）
            no_download_accounts = [
                r["username"] for r in successful_accounts
                if not r["downloads"] and r.get("message")
            ]

            # 發送執行摘要
            self.email_notifier.send_execution_summary(
                function_name=self.current_function_name or "未知功能",
                total_accounts=len(results),
                successful_accounts=len(successful_accounts),
                failed_accounts=len(other_failed_accounts),
                security_warning_accounts=len(security_warning_accounts),
                total_downloads=total_downloads,
                total_execution_minutes=self.total_execution_minutes if hasattr(self, "total_execution_minutes") else 0,
                downloaded_files=all_downloaded_files,
                failed_accounts_details=failed_accounts_details,
                executed_accounts=executed_accounts,
                no_download_accounts=no_download_accounts,
            )

            # 如果有密碼安全警告，額外發送詳細通知
            if security_warning_accounts:
                self.email_notifier.send_security_warning_notification(
                    function_name=self.current_function_name or "未知功能",
                    security_warning_accounts=security_warning_accounts,
                )

        print("=" * 80)
