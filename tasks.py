import argparse
import json
import os
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlparse

import requests
from dotenv import load_dotenv
from playwright.sync_api import (
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from cookie_storage import (
    decrypt_storage_state_to_file,
    encrypt_storage_state_b64,
    save_storage_state,
)

load_dotenv(".env")

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = (
    os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    or os.environ.get("SUPABASE_KEY")
    or os.environ.get("SUPABASE_ANON_KEY")
    or ""
).strip()
SUPABASE_SESSION_TABLE = (
    os.environ.get("SUPABASE_SESSION_TABLE", "session_states").strip()
    or "session_states"
)
STORAGE_STATE_KEY = os.environ.get("STORAGE_STATE_KEY", "").strip()


def normalize_text(value):
    return "".join(value.split()) if value else ""


def is_kbank_page(url):
    parsed = urlparse(url)
    host = parsed.hostname or ""
    return parsed.scheme == "https" and (
        host == "kbanknow.com" or host.endswith(".kbanknow.com")
    )


def is_kakao_login_page(url):
    parsed = urlparse(url)
    host = parsed.hostname or ""
    return parsed.scheme == "https" and host == "accounts.kakao.com"


class LoginIncompleteError(RuntimeError):
    """Only fixed, application-owned messages; never include page data or credentials."""


def is_authenticated_kbank_page(page):
    if not is_kbank_page(page.url):
        return False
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


def resolve_session_api_user_id(user_id: str) -> str:
    explicit = (
        os.environ.get("SESSION_USER_ID")
        or os.environ.get("SESSION_API_USER_ID")
        or ""
    ).strip()
    if explicit:
        return explicit

    key_map = os.environ.get("SESSION_KEY_MAP", "")
    for pair in key_map.split(","):
        if "=" in pair:
            src, dst = pair.split("=", 1)
            if src.strip() == user_id.strip() and dst.strip():
                return dst.strip()

    clean = user_id.strip()
    return clean.split("@", 1)[0] if "@" in clean else clean


def resolve_user_password(user_id: str) -> str:
    clean_id = (user_id or "").strip()
    local_part = clean_id.split("@", 1)[0] if "@" in clean_id else clean_id
    candidates = [
        f"USER_PW_{clean_id}",
        f"USER_PW_{local_part}",
        f"USER_PW_{local_part.upper()}",
        "USER_PW",
    ]
    for env_key in candidates:
        val = (os.environ.get(env_key) or "").strip()
        if val:
            return val
    return ""


def _supabase_headers(prefer: str | None = None) -> dict[str, str]:
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer
    return headers


def _supabase_table_url() -> str:
    table = quote(SUPABASE_SESSION_TABLE, safe="")
    return f"{SUPABASE_URL}/rest/v1/{table}"


def fetch_remote_session_state(user_id: str, state_path: str) -> bool:
    if not (SUPABASE_URL and SUPABASE_KEY and STORAGE_STATE_KEY):
        print(
            "[세션저장소] Supabase 설정 누락 "
            f"(url={bool(SUPABASE_URL)}, key={bool(SUPABASE_KEY)}, "
            f"state_key={bool(STORAGE_STATE_KEY)})"
        )
        return False

    api_key = resolve_session_api_user_id(user_id)
    try:
        res = requests.get(
            _supabase_table_url(),
            params={
                "api_key": f"eq.{api_key}",
                "select": "payload_b64,updated_at",
                "limit": "1",
            },
            headers=_supabase_headers(),
            timeout=(5, 20),
        )
        if res.status_code != 200:
            print(
                f"[세션저장소] 조회 실패 (api_key={api_key}): "
                f"HTTP {res.status_code} {res.text[:200]}"
            )
            return False

        rows = res.json()
        if not isinstance(rows, list) or not rows:
            print(f"[세션저장소] 저장된 세션이 없습니다 (api_key={api_key}).")
            return False

        row = rows[0]
        payload_b64 = row.get("payload_b64")
        if not payload_b64:
            print(f"[세션저장소] payload_b64 누락 (api_key={api_key})")
            return False

        decrypt_storage_state_to_file(payload_b64, state_path, STORAGE_STATE_KEY)
        print(
            f"[세션저장소] 세션 복원 완료 (user_id={user_id}, api_key={api_key}, "
            f"updated_at={row.get('updated_at')})"
        )
        return True
    except Exception as e:
        print(f"[세션저장소] 세션 조회/복원 실패 (api_key={api_key}): {e}")
        return False


def upload_remote_session_state(user_id: str, state_path: str) -> bool:
    if not (SUPABASE_URL and SUPABASE_KEY and STORAGE_STATE_KEY):
        return False
    if not os.path.exists(state_path):
        return False

    api_key = resolve_session_api_user_id(user_id)
    try:
        payload_b64 = encrypt_storage_state_b64(state_path, STORAGE_STATE_KEY)
        body = {
            "api_key": api_key,
            "payload_b64": payload_b64,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        res = requests.post(
            _supabase_table_url(),
            params={"on_conflict": "api_key"},
            headers=_supabase_headers("resolution=merge-duplicates,return=minimal"),
            json=body,
            timeout=(5, 20),
        )
        if res.status_code not in (200, 201, 204):
            print(
                f"[세션저장소] 업로드 실패 (api_key={api_key}): "
                f"HTTP {res.status_code} {res.text[:200]}"
            )
            return False

        print(f"[세션저장소] 세션 업로드 완료 (user_id={user_id}, api_key={api_key})")
        return True
    except Exception as e:
        print(f"[세션저장소] 세션 업로드 실패 (api_key={api_key}): {e}")
        return False


def cleanup_local_state_file(state_path: str) -> None:
    if os.environ.get("GITHUB_ACTIONS", "").lower() != "true":
        return
    if state_path and os.path.exists(state_path):
        try:
            os.remove(state_path)
            print(f"[세션저장소] 임시 세션 파일 삭제 완료: {state_path}")
        except OSError as e:
            print(f"[세션저장소] 임시 세션 파일 삭제 실패: {e}")


def send_telegram_photo(image_path: str, caption: str = "") -> None:
    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("[알림] TELEGRAM_TOKEN 또는 TELEGRAM_CHAT_ID가 없어 전송을 건너뜁니다.")
        return

    safe_caption = caption[:1024]
    api_url = f"https://api.telegram.org/bot{token}/sendPhoto"
    with open(image_path, "rb") as photo:
        response = requests.post(
            api_url,
            data={"chat_id": chat_id, "caption": safe_caption},
            files={"photo": photo},
            timeout=(5, 20),
        )
    response.raise_for_status()
    print("[알림] 텔레그램 캡처 전송 완료")


def capture_and_send_login_screenshot(page, user_id: str, tag: str) -> None:
    shot_path = f"kakao_login_{tag}.png"
    delay_sec = float(os.environ.get("TELEGRAM_SHOT_DELAY_SEC", "2"))
    try:
        if delay_sec > 0:
            time.sleep(delay_sec)
        page.screenshot(path=shot_path, full_page=True)
        caption = (
            f"[K-Bank] 카카오 로그인 화면 ({tag})\n"
            f"user: {user_id}\n"
            f"url: {page.url[:300]}"
        )
        send_telegram_photo(shot_path, caption=caption)
    except Exception as e:
        print(f"[알림] 로그인 화면 캡처/전송 실패 ({tag}): {e}")
    finally:
        if os.path.exists(shot_path):
            try:
                os.remove(shot_path)
            except OSError:
                pass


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


def fill_first_matching(page, selectors, value, field_label):
    for selector in selectors:
        loc = page.locator(selector)
        try:
            if loc.count() > 0 and loc.first.is_visible(timeout=1500):
                loc.first.fill(value, timeout=5000)
                print(f"[진단] {field_label} 입력 성공 (selector={selector})")
                return True
        except Exception as e:
            print(f"[진단] {field_label} 입력 시도 실패 (selector={selector}): {e}")
    print(f"[진단] {field_label} 입력란을 찾지 못했습니다. selectors={selectors}")
    return False


def diagnose_and_attempt_kakao_login(page, user_id, user_pw):
    print(f"[진단] 로그인 진입 URL: {page.url}")
    print(
        f"[진단] env 키 확인: USER_PW_{user_id} 존재={bool(os.environ.get(f'USER_PW_{user_id}'))}, "
        f"USER_PW 존재={bool(os.environ.get('USER_PW'))}, 최종 pw 길이={len(user_pw) if user_pw else 0}"
    )

    input_meta = page.evaluate(
        """() => {
        const inputs = Array.from(document.querySelectorAll('input'));
        return inputs.map((el, idx) => ({
            idx,
            id: el.id || '',
            name: el.name || '',
            type: el.type || '',
            placeholder: el.placeholder || '',
            visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
        }));
    }"""
    )
    print(f"[진단] 화면 input 목록: {input_meta}")

    id_selectors = [
        "#loginId--1",
        "input[name='loginId']",
        "input[type='email']",
        "input[type='text']",
    ]
    pw_selectors = [
        "#password--2",
        "input[name='password']",
        "input[type='password']",
    ]

    id_filled = fill_first_matching(page, id_selectors, user_id, "ID")
    pw_filled = False
    if user_pw:
        pw_filled = fill_first_matching(page, pw_selectors, user_pw, "PASSWORD")
    else:
        print("[진단] 비밀번호가 비어 있어 입력을 건너뜁니다.")

    submitted = False
    if id_filled and pw_filled:
        submit_selectors = [
            "button.btn_g.highlight.submit",
            "button[type='submit']",
            "button:has-text('로그인')",
        ]
        for sel in submit_selectors:
            btn = page.locator(sel)
            try:
                if btn.count() > 0 and btn.first.is_visible(timeout=1000):
                    btn.first.click(timeout=3000, no_wait_after=True)
                    submitted = True
                    print(f"[진단] 로그인 버튼 클릭 시도 (selector={sel})")
                    break
            except Exception as e:
                print(f"[진단] 로그인 버튼 클릭 실패 (selector={sel}): {e}")

    if submitted:
        capture_and_send_login_screenshot(page, user_id, "after_click")

    sleep_sec = int(os.environ.get("LOGIN_WAIT_SEC", "40"))
    print(f"[진단] 로그인 완료/캡차 대기 {sleep_sec}초 시작")
    time.sleep(sleep_sec)

    try:
        body_snippet = normalize_text(page.locator("body").inner_text(timeout=2000))[:180]
    except Exception:
        body_snippet = ""
    print(f"[진단] 대기 후 URL: {page.url} | snippet={body_snippet}")

    if is_kakao_login_page(page.url):
        capture_and_send_login_screenshot(page, user_id, "after_wait")
        raise LoginIncompleteError(
            "카카오 로그인 화면에서 벗어나지 못했습니다 (캡차/2차인증/비밀번호 확인 필요)."
        )


def click_action_link(page, button_name: str, timeout_ms: int = 5000):
    link = page.get_by_role("link", name=button_name)
    try:
        with page.expect_popup(timeout=min(timeout_ms, 4000)) as popup_info:
            link.click(timeout=timeout_ms, no_wait_after=True)
        popup = popup_info.value
        try:
            popup.wait_for_load_state("domcontentloaded", timeout=15000)
        except PlaywrightTimeoutError:
            print("[진단] 팝업 domcontentloaded 타임아웃, 현재 URL로 계속 진행")
        return popup
    except PlaywrightTimeoutError:
        try:
            page.wait_for_load_state("domcontentloaded", timeout=10000)
        except PlaywrightTimeoutError:
            print("[진단] 버튼 클릭 후 domcontentloaded 타임아웃, 현재 URL로 계속 진행")
        return page


def run(
    playwright: Playwright, event_code: str, user_id: str, user_pw: str | None
) -> None:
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

    api_key = resolve_session_api_user_id(user_id)
    state_path = f"{user_id}.json"
    fetched_remote = fetch_remote_session_state(user_id, state_path)
    file_path = state_path if os.path.exists(state_path) else None
    print(
        f"[진단] storage_state 파일 사용 여부: {bool(file_path)} "
        f"({state_path}, api_key={api_key}, remote_fetched={fetched_remote})"
    )

    headless = os.environ.get("HEADLESS", "false").lower() in ("1", "true", "yes")
    browser = playwright.webkit.launch(headless=headless)
    context = browser.new_context(
        **playwright.devices["iPhone 13"],
        ignore_https_errors=True,
        storage_state=file_path,
    )
    page = context.new_page()

    session_dirty = False
    try:
        try:
            page.goto(starts_with, wait_until="domcontentloaded", timeout=30000)
            if button_name:
                page = click_action_link(page, button_name, timeout_ms=5000)
            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except PlaywrightTimeoutError:
                print("[진단] networkidle 타임아웃, 현재 URL 기준으로 로그인 여부 확인")

            if not is_kakao_login_page(page.url):
                print("기존 로그인 정보 이용")
            else:
                diagnose_and_attempt_kakao_login(page, user_id, user_pw)
                context.storage_state(path=state_path)
                session_dirty = True
                print(f"[진단] storage_state 저장 완료: {state_path}")
        except Exception as e:
            print(f"초기 로그인 중 오류가 발생하여 URL 처리를 중단합니다: {e}")
            return

        for i, url in enumerate(unique_urls, 1):
            print(f"[{i}/{len(unique_urls)}] {url} 처리 시작")
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=20000)
                if is_kakao_login_page(page.url):
                    print("세션이 만료되어 카카오 로그인 화면으로 이동했습니다. 실행을 중단합니다.")
                    break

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
                    page.get_by_role("link", name=button_name).click(
                        timeout=2000, no_wait_after=True
                    )
                    if is_kakao_login_page(page.url):
                        print("버튼 클릭 후 카카오 로그인 화면으로 이동했습니다. 실행을 중단합니다.")
                        break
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
        try:
            context.close()
        finally:
            browser.close()
        if session_dirty:
            upload_remote_session_state(user_id, state_path)
        cleanup_local_state_file(state_path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--event_code", default=os.environ.get("EVENT_CODE"))
    parser.add_argument("--user_id", default=os.environ.get("USER_ID"))
    args = parser.parse_args()

    cli_event_code = args.event_code
    cli_user_id = args.user_id
    if not cli_event_code or not cli_user_id:
        raise ValueError("event_code와 user_id가 필요합니다.")

    cli_user_pw = resolve_user_password(cli_user_id)

    with sync_playwright() as playwright:
        run(playwright, cli_event_code, cli_user_id, cli_user_pw)
