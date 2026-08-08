import time
from datetime import datetime, timedelta
from seleniumbase import Driver

class AuthManager:
    def __init__(self):
        self.token_timestamp = None
        self.token_lifetime = timedelta(hours=11)
        self.cookies = {}
        self.auth_token = None
        self.user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

    def should_refresh(self):
        if not self.token_timestamp:
            return True
        elapsed = datetime.now() - self.token_timestamp
        return elapsed >= self.token_lifetime

    def refresh_tokens(self):
        print("Launching SeleniumBase to bypass Cloudflare...")
        # UC=True is essential for Cloudflare bypass
        driver = Driver(uc=True, headless=True)
        
        try:
            driver.get("https://www.upwork.com/nx/search/jobs/")
            print("Waiting for Cloudflare verification...")
            time.sleep(15)  

            # CRITICAL: Capture the exact User-Agent used by this browser session
            self.user_agent = driver.execute_script("return navigator.userAgent")
            
            raw_cookies = driver.get_cookies()
            for cookie in raw_cookies:
                self.cookies[cookie['name']] = cookie['value']
                if cookie['name'] in ['UniversalSearchNuxt_vt', 'oauth2_global_js_token']:
                    self.auth_token = cookie['value']
            
            if not self.auth_token:
                token_data = driver.execute_script("return localStorage.getItem('oauth2_global_js_token')")
                if token_data:
                    self.auth_token = token_data
            
            if self.auth_token:
                print(f"Successfully extracted fresh tokens! (UA: {self.user_agent[:60]}...)")
            else:
                print("Warning: Auth token not found. Upwork might be blocking this session.")

            self.token_timestamp = datetime.now()
            
        finally:
            driver.quit()
