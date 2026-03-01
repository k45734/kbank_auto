import time
import os
import json
import requests
import argparse
import asyncio
import threading
from playwright.sync_api import Playwright, sync_playwright, TimeoutError as PlaywrightTimeoutError
from dotenv import load_dotenv
from telegram import Bot

load_dotenv('.env')


def notify(message):
    print(message)
    telegram_token = os.getenv('TELEGRAM_TOKEN')
    telegram_chat_id = os.getenv('TELEGRAM_CHAT_ID')
    if telegram_token and telegram_chat_id:
        try:
            bot = Bot(token=telegram_token)

            async def send_message():
                await bot.send_message(chat_id=telegram_chat_id, text=message, disable_notification=True)

            def send():
                asyncio.run(send_message())

            thread = threading.Thread(target=send)
            thread.start()
            thread.join()  # Wait for the message to be sent before continuing
        except Exception as e:
            print(f"Failed to send Telegram message: {e}")


def dump_page_html(page, label, user_id, event_code):
    safe_label = label.replace(" ", "_")
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    filename = f"page_{safe_label}_{event_code}_{user_id}_{timestamp}.html"
    try:
        html = page.content()
    except Exception as e:
        notify(f"케이뱅크 이벤트 - 페이지 HTML을 가져오지 못했습니다 ({label}): {e}")
        return

    # try:
    #     with open(filename, "w", encoding="utf-8") as f:
    #         f.write(html)
    #     notify(f"케이뱅크 이벤트 - 페이지 HTML 저장: {filename}")
    # except Exception as e:
    #     notify(f"케이뱅크 이벤트 - 페이지 HTML을 파일로 저장하지 못했습니다 ({label}): {e}")

    print(f"\n----- {label} page HTML start -----\n")
    print(html)
    print(f"\n----- {label} page HTML end -----\n")


def normalize_text(value):
    return "".join(value.split()) if value else ""


def wait_for_text_in_locator(page, selector, expected_text, timeout=10, poll_interval=0.5):
    normalized_expected = normalize_text(expected_text)
    if not normalized_expected:
        return False, ""

    locator = page.locator(selector).first
    deadline = time.monotonic() + timeout
    last_text = ""

    while time.monotonic() < deadline:
        try:
            current_text = locator.inner_text(timeout=int(max(poll_interval * 1000, 100)))
        except PlaywrightTimeoutError:
            current_text = ""
        except Exception:
            current_text = ""

        last_text = current_text
        if normalized_expected in normalize_text(current_text):
            return True, current_text
        time.sleep(poll_interval)

    return False, last_text


def get_event_info(event_code):
    url = "https://papercollector.ai-demo.duckdns.org/v1/api/event_info"
    data = {"event_code": event_code}
    headers = {"Content-Type": "application/json"}
    response = requests.post(url, data=json.dumps(data), headers=headers)
    response_data = response.json()
    return response_data


def get_event_url(event_code):
    url = "https://papercollector.ai-demo.duckdns.org/v1/api/event_plus"
    data = {"event_code": event_code}
    headers = {"Content-Type": "application/json"}
    response = requests.post(url, data=json.dumps(data), headers=headers)
    response_data = response.json()
    return response_data


def write_event_data(event_code):
    with open(f'event_data.json', 'w', encoding='utf-8') as f:
        try:
            response_data = get_event_url(event_code)
            json.dump(response_data, f, ensure_ascii=False, indent=4)
            notify("케이뱅크 이벤트 - 이벤트 정보를 업데이트했습니다.")
        except Exception as e:
            notify(f"케이뱅크 이벤트 - 이벤트 정보를 업데이트하는데 실패했습니다 - {e}")


def update_event_data(event_code):
    def load_event_data():
        with open('event_data.json', 'r', encoding='utf-8') as f:
            return json.load(f)

    if os.path.exists('event_data.json'):
        stored_data = load_event_data()
        if any(key not in stored_data for key in ["event_code", "event_count", "updated_at"]):
            write_event_data(event_code)
            return load_event_data()
        try:
            check_data = get_event_info(event_code)
            if stored_data["event_code"] == event_code and stored_data["event_count"] == check_data["event_count"] and \
                    stored_data["updated_at"] == check_data["updated_at"]:
                notify("케이뱅크 이벤트 - 이벤트 정보가 최신입니다.")
            else:
                write_event_data(event_code)
                return load_event_data()
        except Exception as e:
            notify(f"케이뱅크 이벤트 - 이벤트 정보가 최신인지 확인할 수 없으나 계속 진행합니다. - {e}")
        return stored_data

    write_event_data(event_code)
    return load_event_data()


def run(playwright: Playwright) -> None:
    notify("케이뱅크 이벤트 - 폐지 줍기 시작")
    response_data = update_event_data(event_code)
    urls = response_data["urls"]
    button_name = response_data["button_name"]
    starts_with = response_data["starts_with"]
    end_xpath = response_data["end_xpath"]
    end_text = response_data["end_text"]

    if os.path.exists(f'visited_urls_{event_code}_{user_id}.txt'):
        with open(f'visited_urls_{event_code}_{user_id}.txt', 'r') as f:
            visited_urls = set(f.read().splitlines())
    else:
        visited_urls = set()

    unique_urls = set(urls) - visited_urls
    unique_urls_count = len(unique_urls)
    notify(f'케이뱅크 이벤트 - 처리 가능한 이벤트 URL 수: {unique_urls_count}')
    if unique_urls_count <= 0:
        notify('케이뱅크 이벤트 - 처리 가능한 이벤트 URL이 없습니다.')
        return

    browser = playwright.webkit.launch(headless=True)
    file_path = f"{user_id}.json"
    file_path = file_path if os.path.exists(file_path) else None
    context = browser.new_context(**playwright.devices["iPhone 13"], ignore_https_errors=True,
                                  storage_state=file_path)
    page = context.new_page()
    try:
        page.goto(starts_with, timeout=30000)
        #notify(f'케이뱅크 이벤트 - starts_with URL 주소인듯 ?: {starts_with}')
        # dump_page_html(page, "initial", user_id, event_code)
        page.get_by_role("link", name=button_name).click()
        page.wait_for_load_state("networkidle")
        # dump_page_html(page, "after_login_click", user_id, event_code)
        if not page.url.startswith("https://accounts.kakao.com/login/"):
            notify("케이뱅크 이벤트 - 기존 로그인 정보 이용")
        else:
            if not user_pw:
                notify(f"케이뱅크 이벤트 - '{user_id}'의 비밀번호가 .env 파일에 설정되어 있지 않습니다.")
                return
            page.fill("#loginId--1", user_id)
            page.fill("#password--2", user_pw)
            page.click('button[type="submit"].btn_g.highlight.submit')
            page.wait_for_load_state("networkidle")
            # dump_page_html(page, "after_login_submit", user_id, event_code)
        storage = context.storage_state(path=user_id + ".json")
        notify(f"케이뱅크 이벤트 - {user_id}.json 갱신 완료")
    except Exception as e:
        notify(f"케이뱅크 이벤트 - 로그인 중 오류가 발생하여 폐지 수집을 중단합니다: {e}")
        return

    # tasks.py의 run 함수 내 loop 부분 수정 제안

    for i, url in enumerate(unique_urls, 1):
        print(f'{url} 처리 시작')
        try:
            page.goto(url, wait_until="networkidle", timeout=30000)
        
            # 버튼 클릭 전, 버튼이 있는지 확인
            btn = page.get_by_role("link", name=button_name)
            if btn.is_visible():
                btn.click(timeout=5000)
                time.sleep(3) # 애니메이션이나 전환 대기
            else:
                notify(f"[{i}번] '{button_name}' 버튼을 찾을 수 없습니다. 건너뜁니다.")
                continue

            if end_xpath and end_text:
                selector = end_xpath.strip()
                if not selector.startswith("xpath="):
                    # 기본적인 XPath 판별 로직
                    if any(x in selector for x in ["/", "@", "[", "text()"]):
                        selector = f"xpath={selector}"
            
                # [수정 포인트] 찾지 못했을 때의 상세 로그 출력
                found, last_seen_text = wait_for_text_in_locator(
                    page, selector, end_text, timeout=10
                )
            
                if found:
                    notify(f"오늘의 이벤트 참여를 완료했습니다. (매칭 텍스트: {end_text})")
                    break
                else:
                    # [강조] 아무것도 안 뜰 때를 대비해 현재 페이지 전체 텍스트를 일부 가져옵니다.
                    current_page_text = page.evaluate("() => document.body.innerText[:100]")
                    notify(f"실패: '{end_text}' 못 찾음. 현재 화면 요약: {current_page_text}...")
        
            # 성공 시 방문 목록 저장
            with open(f'visited_urls_{event_code}_{user_id}.txt', 'a') as f:
                f.write(f'{url}\n')
            
        except Exception as e:
            print(f"{i}번 URL 처리 중 오류 발생: {e}")
            continue
    context.close()
    browser.close()


with sync_playwright() as playwright:
    parser = argparse.ArgumentParser()
    parser.add_argument('--event_code', type=str, required=True, help='이벤트 코드')
    parser.add_argument('--user_id', type=str, required=True, help='카카오톡 ID')
    args = parser.parse_args()
    event_code = args.event_code
    user_id = args.user_id
    user_pw = os.getenv(f'USER_PW_{user_id}')
    run(playwright)
