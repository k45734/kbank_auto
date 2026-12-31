import time
import argparse
import os
import json
import requests
from urllib.parse import urlparse, quote
from cookie_storage import save_storage_state
from playwright.sync_api import Playwright, sync_playwright, TimeoutError as PlaywrightTimeoutError
from dotenv import load_dotenv

load_dotenv('.env')


def normalize_text(value):
    return "".join(value.split()) if value else ""


def is_kbank_page(url):
    parsed = urlparse(url)
    host = parsed.hostname or ""
    return parsed.scheme == "https" and (host == "kbanknow.com" or host.endswith(".kbanknow.com"))


class LoginIncompleteError(RuntimeError):
    """Only fixed, application-owned messages; never include page data or credentials."""


def is_authenticated_kbank_page(page):
    if not is_kbank_page(page.url):
        return False
    # 공개 진입 화면과 OAuth 오류 화면도 케이뱅크 도메인입니다.
    # 서버가 렌더링한 이벤트 인증 정보를 확인하고 값 자체는 가져오지 않습니다.
    return page.evaluate("""() => {
        const data = window.actionData || window;
        return Boolean(data.mweb_sid && data.mweb_bdu
            && !data.error && !data.error_code && !data.error_description);
    }""") is True


def wait_for_event_result(page, timeout=10):
    # 이 이벤트는 카카오 인증에서 돌아오면 applyBenefit()을 자동 실행하고
    # P3에 결과를 표시합니다. 진입 화면의 참여 버튼은 이 화면에 없습니다.
    if (not is_kbank_page(page.url)
            or urlparse(page.url).path.rstrip("/") != "/banking/ib20/mnu/WBKMBJ000006"):
        return False
    try:
        page.locator("#WBKMBJ0000060100V_P3").wait_for(
            state="visible", timeout=int(timeout * 1000))
        return True
    except PlaywrightTimeoutError:
        return False


def is_already_participated(text, already_participated_text=None):
    if not isinstance(text, str) or not isinstance(already_participated_text, str):
        return False
    expected = normalize_text(already_participated_text)
    return bool(expected) and expected in normalize_text(text)


def participation_history_path(event_code, user_id):
    return f"confirmed_participation_{quote(event_code, safe='')}_{quote(user_id, safe='')}.json"


def load_participation_history(path):
    if not os.path.exists(path):
        return set()
    with open(path, encoding="utf-8") as stream:
        urls = json.load(stream)
    if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
        raise ValueError("참여 확인 기록 형식이 올바르지 않습니다")
    return set(urls)


def record_already_participated(page, text, url, history, path, already_participated_text=None):
    if not is_already_participated(text, already_participated_text):
        return False
    if not is_authenticated_kbank_page(page):
        raise LoginIncompleteError("이미 참여 안내 화면에서 인증 상태를 확인하지 못했습니다")
    # 임시 파일과 원자적 교체를 사용해 저장 실패 시 기존 기록을 보존합니다.
    updated = history | {url}
    save_storage_state(sorted(updated), path)
    history.add(url)
    print("이미 참여한 URL로 확인되어 기록했습니다. 다음 실행부터 제외합니다.")
    return True


def wait_for_completion(page, expected_text, timeout=10, poll_interval=0.5, already_participated_text=None):
    normalized_expected = normalize_text(expected_text)
    if not normalized_expected and not normalize_text(already_participated_text):
        return False, ""

    # 팝업 ID/활성 클래스가 바뀌어도 표시된 완료 문구를 찾습니다.
    # text_content는 숨겨진 완료 팝업까지 읽으므로 inner_text를 사용합니다.
    locator = page.locator("body")
    deadline = time.monotonic() + timeout
    last_text = ""

    while time.monotonic() < deadline:
        try:
            current_text = locator.inner_text(timeout=int(max(poll_interval * 1000, 100)))
        except PlaywrightTimeoutError:
            current_text = ""

        last_text = current_text
        if normalized_expected and normalized_expected in normalize_text(current_text):
            return True, current_text
        if is_already_participated(current_text, already_participated_text):
            return False, current_text
        time.sleep(poll_interval)

    return False, last_text


def get_event_info(event_code):
    url = "https://papercollector.saveto.duckdns.org/v1/api/event_info"
    data = {"event_code": event_code}
    headers = {"Content-Type": "application/json"}
    response = requests.post(url, data=json.dumps(data), headers=headers)
    response_data = response.json()
    return response_data


def get_event_url(event_code):
    url = "https://papercollector.saveto.duckdns.org/v1/api/event_plus"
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
            print("이벤트 정보를 업데이트했습니다.")
        except Exception as e:
            print(f"이벤트 정보를 업데이트하는데 실패했습니다 - {e}")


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
            stored_data["already_participated_text"] = check_data.get("already_participated_text")
            if stored_data["event_code"] == event_code and stored_data["event_count"] == check_data["event_count"] and \
                    stored_data["updated_at"] == check_data["updated_at"]:
                print("이벤트 정보가 최신입니다.")
            else:
                write_event_data(event_code)
                return load_event_data()
        except Exception as e:
            stored_data["already_participated_text"] = None
            print(f"이벤트 정보가 최신인지 확인할 수 없으나 계속 진행합니다. - {e}")
        return stored_data

    write_event_data(event_code)
    return load_event_data()


def run(playwright: Playwright) -> None:
    response_data = update_event_data(event_code)
    urls = response_data["urls"]
    button_name = response_data["button_name"]
    starts_with = response_data["starts_with"]
    end_text = response_data["end_text"]
    already_participated_text = response_data.get("already_participated_text")

    # 기존 방문 기록에는 실패한 URL도 포함되므로 제외 기준으로 사용하지 않습니다.
    history_path = participation_history_path(event_code, user_id)
    history = load_participation_history(history_path)
    unique_urls = list(dict.fromkeys(url.strip() for url in urls if url.strip()))
    unique_urls = [url for url in unique_urls if url not in history]
    if starts_with in history and unique_urls:
        starts_with = unique_urls[0]
    unique_urls_count = len(unique_urls)
    print(f'처리 가능한 이벤트 URL 수: {unique_urls_count}')
    if unique_urls_count <= 0:
        print('처리 가능한 이벤트 URL이 없습니다.')
        return

    browser = playwright.webkit.launch(headless=False)
    file_path = f"{user_id}.json"
    file_path = file_path if os.path.exists(file_path) else None
    context = browser.new_context(**playwright.devices["iPhone 13"], ignore_https_errors=True,
                                      storage_state=file_path)
    page = context.new_page()

    try:
        page.goto(starts_with, wait_until="domcontentloaded", timeout=30000)
        page.get_by_role("link", name=button_name).click()
        page.wait_for_load_state("networkidle")
        if not page.url.startswith("https://accounts.kakao.com/login/"):
            print("기존 로그인 정보 이용")
        else:
            page.fill("#loginId--1", user_id)
            if user_pw is not None:
                page.fill("#password--2", user_pw)
            time.sleep(40)  # 캡챠 등 로그인하는데 시간이 좀 많이 소요되어서 시간을 넉넉히 잡아두었습니다. 필요에 따라 조절하세요.
            storage = context.storage_state(path=user_id + ".json")
    except Exception as e:
        print(f"초기 로그인 중 오류가 발생하여 URL 처리를 중단합니다: {e}")
        try:
            context.close()
        finally:
            browser.close()
        return

    try:
        for i, url in enumerate(unique_urls, 1):
            print(f'{url} 처리 시작')
            try:
                page.goto(url, wait_until="domcontentloaded")
                result_visible = wait_for_event_result(page)
                completed, text = wait_for_completion(
                    page, end_text, timeout=10 if result_visible else 0.5,
                    already_participated_text=already_participated_text)
                already_participated = record_already_participated(
                    page, text, url, history, history_path, already_participated_text)
                if completed:
                    print("오늘의 이벤트 참여를 완료했습니다.")
                    break
                if already_participated or result_visible:
                    continue
                page.get_by_role("link", name=button_name).click(timeout=3000)
                completed, text = wait_for_completion(
                    page, end_text, already_participated_text=already_participated_text)
                already_participated = record_already_participated(
                    page, text, url, history, history_path, already_participated_text)
                if completed:
                    print("오늘의 이벤트 참여를 완료했습니다.")
                    break
                if not already_participated:
                    print("참여 여부를 확인하지 못했습니다. 이 URL은 다음 실행에 재시도합니다.")
            except Exception as e:
                print(f"{i}번 URL 처리 중 오류 발생: {e}")
                continue
    finally:
        context.close()
        browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--event_code", default=os.environ.get("EVENT_CODE"))
    parser.add_argument("--user_id", default=os.environ.get("USER_ID"))
    args = parser.parse_args()

    user_id = args.user_id
    event_code = args.event_code
    user_pw = (
        os.environ.get(f"USER_PW_{user_id}")
        if user_id
        else None
    ) or os.environ.get("USER_PW")

    if not event_code:
        raise ValueError("event_code가 필요합니다 (--event_code 또는 EVENT_CODE).")

    with sync_playwright() as playwright:
        run(playwright)