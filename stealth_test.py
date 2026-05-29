import time
import undetected_chromedriver as uc


def create_stealth_driver():
    options = uc.ChromeOptions()

    options.add_argument("--window-size=1920,1080")
    options.add_argument("--disable-notifications")
    options.add_argument("--disable-popup-blocking")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")

    # IMPORTANT: Do NOT hardcode Chrome version
    # UC will auto-detect installed Chrome (109 or 143)

    driver = uc.Chrome(
        options=options,
        use_subprocess=True,   # safer on Windows
    )
    return driver


def run_stealth_test():
    driver = create_stealth_driver()

    driver.get("https://bot.sannysoft.com")

    print("\n[STEALTH TEST]")
    print("• Do NOT touch the browser")
    print("• Do NOT open DevTools")
    print("• Observe results for 60 seconds\n")

    time.sleep(60)

    driver.quit()


if __name__ == "__main__":
    run_stealth_test()
