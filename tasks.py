import argparse
import json
import os
import time
from urllib.parse import quote, urlparse

import requests
from dotenv import load_dotenv
from playwright.sync_api import (
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from cookie_storage import save_storage_state

load_dotenv(".env")


def normalize_text(value):
    return "".join(value.split()) if value else ""


def is_kbank_page(url):
    parsed = urlparse(url)
    host = parsed.hostname or ""
    return parsed.scheme == "https" and (
        host == "kbanknow.com" or host.endswith(".kbanknow.com")
    )


class LoginIncompleteError(RuntimeError):
    """Only fixed, application-owned messages; never include page data or credentials."""


def is_authenticated_kbank_page(page):
    if not is_kbank_page(page.url):
        return False
    # 공개 진입 화면과 OAuth 오류 화면도 케이뱅크 도메인입니다.
    # 서버가 렌더링한 이벤트 인증 정보를 확인하고 값 자체는 가져오지 않습니다.
    return (
        page.evaluate(
            """() => {
        const data = window.actionData || window;
        return Boolean(data.mweb_sid && data.mweb_bdu
            && !data.error && !data.error_code && !data.error_description);
    }"""
        )
        is True
    )


def wait_for_event_result(page, timeout=5):
    # 이 이벤트는 카카오 인증에서 돌아오면 applyBenefit()을 자동 실행하고
    # P3에 결과를 표시합니다. 진입 화면의 참여 버튼은 이 화면에 없습니다.
    if (
        not is_kbank_page(page.url)
        or urlparse(page.url).path.rstrip("/") != "/banking/ib20/mnu/WBKMBJ000006"
    ):
        return False
    try:
        page.locator("#WBKMBJ0000060100V_P3").wait_for(
            state="visible", timeout=int(timeout * 1000)
        )
        return True
    except PlaywrightTimeoutError:
        return False


def is_already_participated(text, already_participated_text=None):
    if not isinstance(text, str) or not isinstance(already_participated_text, str):
        return False
    expected = normalize_text(already_participated_text)
    return bool(expected) and expected in normalize_text(text)


def participation_history_path(event_code, user_id):
    return (
        f"confirmed_participation_{quote(event_code, safe='')}_"
        f"{quote(user_id, safe='')}.json"
    )


def skipped_urls_path(event_code, user_id):
    return f"skipped_urls_{quote(event_code, safe='')}_{quote(user_id, safe='')}.json"


def load_url_set(path):
    if not os.path.exists(path):
        return set()
    with open(path, encoding="utf-8") as stream:
        urls = json.load(stream)
    if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
        raise ValueError("URL 기록 형식이 올바르지 않습니다")
    return set(urls)


def record_already_participated(
    page, text, url, history, path, already_participated_text=None
):
    if not is_already_participated(text, already_participated_text):
        return False
    if not is_authenticated_kbank_page(page):
        raise LoginIncompleteError(
            "이미 참여 안내 화면에서 인증 상태를 확인하지 못했습니다"
        )
    updated = history | {url}
    save_storage_state(sorted(updated), path)
    history.add(url)
    print("이미 참여한 URL로 확인되어 기록했습니다. 다음 실행부터 제외합니다.")
    return True


def wait_for_completion(
    page, expected_text, timeout=5, poll_interval=0.5, already_participated_text=None
):
    normalized_expected = normalize_text(expected_text)
    if not normalized_expected and not normalize_text(already_participated_text):
        return False, ""

    locator = page.locator("body")
    deadline = time.monotonic() + timeout
    last_text = ""

    while time.monotonic() < deadline:
        try:
            current_text = locator.inner_text(
                timeout=int(max(poll_interval * 1000, 100))
            )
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
    response = requests.post(url, data=json.dumps(data), headers=headers, timeout=20)
    response.raise_for_status()
    return response.json()


def get_event_url(event_code):
    url = "https://papercollector.saveto.duckdns.org/v1/api/event_plus"
    data = {"event_code": event_code}
    headers = {"Content-Type": "application/json"}
    response = requests.post(url, data=json.dumps(data), headers=headers, timeout=20)
    response.raise_for_status()
    return response.json()


def write_event_data(event_code):
    try:
        response_data = get_event_url(event_code)
        if not isinstance(response_data, dict) or "urls" not in response_data:
            raise ValueError(f"예상과 다른 event_plus 응답 형식: {response_data}")
        save_storage_state(response_data, "event_data.json")
        print("이벤트 정보를 업데이트했습니다.")
    except Exception as e:
        print(f"이벤트 정보를 업데이트하는데 실패했습니다 - {e}")


def update_event_data(event_code):
    def load_event_data():
        with open("event_data.json", "r", encoding="utf-8") as f:
            return json.load(f)

    if os.path.exists("event_data.json"):
        stored_data = load_event_data()
        if any(
            key not in stored_data
            for key in ["event_code", "event_count", "updated_at", "urls"]
        ):
            write_event_data(event_code)
            return load_event_data()
        try:
            check_data = get_event_info(event_code)
            stored_data["already_participated_text"] = check_data.get(
                "already_participated_text"
            )
            if (
                stored_data["event_code"] == event_code
                and stored_data["event_count"] == check_data.get("event_count")
                and stored_data["updated_at"] == check_data.get("updated_at")
            ):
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


def run(playwright: Playwright, event_code: str, user_id: str, user_pw: str | None) -> None:
    response_data = update_event_data(event_code)
    urls = response_data.get("urls") or []
    button_name = response_data.get("button_name", "")
    starts_with = response_data.get("starts_with", "")
    end_text = response_data.get("end_text", "")
    already_participated_text = response_data.get("already_participated_text")

    history_path = participation_history_path(event_code, user_id)
    history = load_url_set(history_path)

    skip_path = skipped_urls_path(event_code, user_id)
    skipped = load_url_set(skip_path)
    skip_unconfirmed = os.environ.get("SKIP_UNCONFIRMED", "false").lower() in (
        "1",
        "true",
        "yes",
    )

    unique_urls = list(dict.fromkeys(url.strip() for url in urls if url.strip()))
    unique_urls = [
        url for url in unique_urls if url not in history and url not in skipped
    ]
    if (starts_with in history or starts_with in skipped) and unique_urls:
        starts_with = unique_urls[0]

    total_remaining = len(unique_urls)
    max_urls_env = os.environ.get("MAX_URLS_PER_RUN", "").strip()
    if max_urls_env:
        max_urls = max(int(max_urls_env), 1)
        unique_urls = unique_urls[:max_urls]

    print(
        f"남은 URL 수: {total_remaining}, 이번 실행 처리 대상: {len(unique_urls)}"
    )
    if not unique_urls:
        print("처리 가능한 이벤트 URL이 없습니다.")
        return

    headless = os.environ.get("HEADLESS", "false").lower() in ("1", "true", "yes")
    browser = playwright.webkit.launch(headless=headless)
    file_path = f"{user_id}.json"
    file_path = file_path if os.path.exists(file_path) else None
    context = browser.new_context(
        **playwright.devices["iPhone 13"],
        ignore_https_errors=True,
        storage_state=file_path,
    )
    page = context.new_page()

    try:
        page.goto(starts_with, wait_until="domcontentloaded", timeout=30000)
        if button_name:
            page.get_by_role("link", name=button_name).click(timeout=5000)
        page.wait_for_load_state("networkidle", timeout=15000)
        if not page.url.startswith("https://accounts.kakao.com/login/"):
            print("기존 로그인 정보 이용")
        else:
            page.fill("#loginId--1", user_id)
            if user_pw is not None:
                page.fill("#password--2", user_pw)
            time.sleep(40)
            context.storage_state(path=f"{user_id}.json")
    except Exception as e:
        print(f"초기 로그인 중 오류가 발생하여 URL 처리를 중단합니다: {e}")
        try:
            context.close()
        finally:
            browser.close()
        return

    try:
        for i, url in enumerate(unique_urls, 1):
            print(f"[{i}/{len(unique_urls)}] {url} 처리 시작")
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=20000)
                result_visible = wait_for_event_result(page, timeout=4)
                completed, text = wait_for_completion(
                    page,
                    end_text,
                    timeout=5 if result_visible else 0.5,
                    already_participated_text=already_participated_text,
                )
                already_participated = record_already_participated(
                    page,
                    text,
                    url,
                    history,
                    history_path,
                    already_participated_text,
                )
                if completed:
                    print("오늘의 이벤트 참여를 완료했습니다.")
                    break
                if already_participated or result_visible:
                    continue

                if button_name:
                    page.get_by_role("link", name=button_name).click(timeout=2000)
                    completed, text = wait_for_completion(
                        page,
                        end_text,
                        timeout=5,
                        already_participated_text=already_participated_text,
                    )
                    already_participated = record_already_participated(
                        page,
                        text,
                        url,
                        history,
                        history_path,
                        already_participated_text,
                    )
                    if completed:
                        print("오늘의 이벤트 참여를 완료했습니다.")
                        break

                if not already_participated:
                    snippet = normalize_text(text)[:150]
                    print(
                        f"참여 여부를 확인하지 못했습니다. (url={page.url}, snippet={snippet})"
                    )
                    if skip_unconfirmed:
                        skipped.add(url)
                        save_storage_state(sorted(skipped), skip_path)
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

    cli_event_code = args.event_code
    cli_user_id = args.user_id
    if not cli_event_code or not cli_user_id:
        raise ValueError("event_code와 user_id가 필요합니다.")

    cli_user_pw = os.environ.get(f"USER_PW_{cli_user_id}") or os.environ.get(
        "USER_PW"
    )

    with sync_playwright() as playwright:
        run(playwright, cli_event_code, cli_user_id, cli_user_pw)
