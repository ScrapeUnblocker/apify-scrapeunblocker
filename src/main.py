import os
import json
import requests
import urllib3
import asyncio
from apify import Actor

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# When parsed_data is requested, the API may answer 202 with a "processing"
# payload while it generates the AI extraction rules for a new domain. Poll a
# few times before giving up instead of treating it as a hard failure.
PARSED_POLL_DELAY_S = 5
PARSED_MAX_POLLS = 6

TARGET_GONE = {404, 410}

# A screenshot's image type -> its `format` and the key-value store record it is saved under.
SCREENSHOT_TYPES = {
    "image/png": ("png", "screenshot.png"),
    "image/jpeg": ("jpeg", "screenshot.jpg"),
}

# Longer than any /getPageSource call runs, so only a hung connection hits it.
REQUEST_TIMEOUT_S = 300


def refusal_code(response):
    """The API's X-SU-Error-Code when it refused this URL outright, else None.

    The code marks a final answer no retry can change: a login or payment page,
    a government site, a secret file, or a path the site serves only to
    verified search-engine crawlers (crawler_only_target)."""
    if response is None or not 400 <= response.status_code < 500:
        return None
    return (response.headers.get("X-SU-Error-Code") or "").strip() or None


def header_int(response, name):
    """An integer response header, or None when it is missing or not a number."""
    try:
        return int(response.headers.get(name, ""))
    except (TypeError, ValueError):
        return None


def target_gone_status(response):
    """The target's own "page does not exist" answer (404/410), or None.

    /getPageSource always exists, so a 404/410 from it is the target site's
    answer, sent with X-Origin-Status. Older API versions returned that same
    answer as a 200 carrying the header, so the header is checked first.
    """
    try:
        origin = int(response.headers.get("X-Origin-Status", ""))
    except (TypeError, ValueError):
        origin = None
    if origin in TARGET_GONE:
        return origin
    return response.status_code if response.status_code in TARGET_GONE else None


async def main():
    async with Actor:
        print("✅ ScrapeUnblocker started")

        input_data = await Actor.get_input() or {}
        url = input_data.get("url")
        parsed_data = bool(input_data.get("parsed_data", False))
        list_elements = bool(input_data.get("list_elements", False))
        markdown = bool(input_data.get("markdown", False))
        main_content_only = bool(input_data.get("main_content_only", True))
        steps = input_data.get("steps") or None
        proxy_country = (input_data.get("proxy_country") or "").strip()
        capture_xhr = (input_data.get("capture_xhr") or "").strip()
        screenshot = bool(input_data.get("screenshot", False))
        screenshot_full_page = bool(input_data.get("screenshot_full_page", False))
        screenshot_format = (input_data.get("screenshot_format") or "png").strip().lower()

        if not url:
            raise Exception("Missing 'url' input")

        # The API refuses these combinations (422): each one returns its own format.
        error = None
        if screenshot and (markdown or parsed_data or list_elements or capture_xhr):
            error = ("A screenshot cannot be combined with Markdown, parsed data, list elements or "
                     "capturing API calls: it returns an image. Turn the other one off.")
        elif capture_xhr and (markdown or parsed_data or list_elements):
            error = ("Capturing the page's API calls cannot be combined with Markdown, parsed data "
                     "or list elements: it returns its own format. Turn the other one off.")
        elif markdown and (parsed_data or list_elements):
            error = ("Markdown cannot be combined with parsed data or list elements: each returns "
                     "its own format. Turn one of them off.")
        elif list_elements and parsed_data:
            error = ("List elements cannot be combined with parsed data: each returns its own "
                     "format. Turn one of them off.")
        if error:
            await Actor.set_status_message(error, is_terminal=True)
            raise ValueError(error)

        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept-Encoding": "gzip, deflate",
            "X-ScrapeUnblocker-Key": os.environ["SCRAPEUNBLOCKER_KEY"],
        }

        params = {"url": url}
        if parsed_data:
            params["parsed_data"] = "true"
        if list_elements:
            params["list_elements"] = "true"
        if markdown:
            params["markdown"] = "true"
            params["main_content_only"] = "true" if main_content_only else "false"
        if steps:
            # Ordered browser actions, JSON-encoded into the query param.
            params["steps"] = json.dumps(steps)
        if proxy_country:
            # Two-letter ISO country code for the exit proxy (e.g. "US", "DE").
            params["proxy_country"] = proxy_country
        if capture_xhr:
            # The page's own XHR/fetch responses whose URL contains this fragment.
            params["capture_xhr"] = capture_xhr
        if screenshot:
            # The answer is the image itself (image/png or image/jpeg).
            params["screenshot"] = "true"
            params["screenshot_full_page"] = "true" if screenshot_full_page else "false"
            params["screenshot_format"] = screenshot_format

        # parsed_data mode may need extra polls for the 202 "processing" state;
        # HTML, Markdown and screenshot modes keep the original single-immediate-retry behaviour.
        # Steps are non-idempotent (a step may submit a form), so they run once.
        max_attempts = PARSED_MAX_POLLS if parsed_data else 2
        if steps:
            max_attempts = 1
        response = None

        for attempt in range(max_attempts):
            response = requests.post(
                "https://api.scrapeunblocker.com/getPageSource",
                headers=headers,
                params=params,
                verify=False,
                timeout=REQUEST_TIMEOUT_S,
            )

            # A missing target page or an outright refusal is final: retrying
            # returns the same answer.
            if (response.status_code == 200 or target_gone_status(response) is not None
                    or refusal_code(response)):
                break

            # AI extraction rules still being generated — wait and re-poll.
            if parsed_data and response.status_code == 202:
                print(f"⏳ Parsing in progress (202). Waiting {PARSED_POLL_DELAY_S}s and re-polling... ({attempt + 1}/{max_attempts})")
                await asyncio.sleep(PARSED_POLL_DELAY_S)
                continue

            print(f"⚠️ Warning: Received status code {response.status_code}. Response: {response.text[:500]}")
            if attempt < max_attempts - 1:
                print("⏳ Retrying immediately...")

        # A user step failed at run time (bad selector, element never appeared).
        # This is a definitive answer, not a transient failure - surface the
        # structured error plus the page state instead of a bare exception.
        if steps and response is not None and response.status_code == 422:
            try:
                err = response.json()
            except Exception:
                err = {"error": "step_failed", "detail": response.text[:500]}
            print(f"⚠️ Step {err.get('step_index')} ({err.get('action')}) failed: {err.get('reason')}")
            await Actor.set_value("OUTPUT", json.dumps(err, ensure_ascii=False), content_type="application/json")
            if screenshot:
                # No screenshot was taken: a failed input, so ERRORS and not the dataset.
                # An invalid step list comes back as {"detail": {...}}.
                step = err.get("detail") if isinstance(err.get("detail"), dict) else err
                index = step.get("step_index")
                label = f"browser step {index + 1}" if isinstance(index, int) else "a browser step"
                if step.get("action"):
                    label += f" ({step['action']})"
                reason = step.get("reason") or step.get("detail") or step.get("error")
                await Actor.set_value("ERRORS", [{"url": url, "error": f"{label[0].upper()}{label[1:]} failed: {reason}",
                                                  "step_error": err}])
                await Actor.set_status_message(
                    f"0 results; {label} failed, not charged - see the ERRORS record",
                    is_terminal=True)
                return
            await Actor.push_data({"url": url, "step_error": err})
            return

        # A URL the API refuses outright is a failed input too: the reason goes
        # to the ERRORS record, nothing to the dataset, so it is not charged.
        # OUTPUT carries the same record, so a run-sync caller gets the reason.
        refusal = refusal_code(response)
        if refusal:
            error = response.text.strip()[:500] or f"This URL cannot be fetched ({refusal})."
            print(f"⚠️ {error}")
            record = {"url": url, "error": error, "error_code": refusal}
            await Actor.set_value("OUTPUT", json.dumps(record, ensure_ascii=False),
                                  content_type="application/json")
            await Actor.set_value("ERRORS", [record])
            await Actor.set_status_message(
                f"0 results; this URL cannot be fetched ({refusal}), not charged - see the ERRORS record")
            return

        # A page that does not exist is a failed input, not a result: it goes to
        # the ERRORS record and never to the dataset, so the user is not charged.
        gone = target_gone_status(response) if response is not None else None
        if gone is not None:
            error = (f"The page does not exist: the site answered HTTP {gone}. This is the site's "
                     "own answer, not a block - retrying returns the same result.")
            print(f"⚠️ {error}")
            if screenshot:
                # The image shows the site's own error page.
                await Actor.set_value("OUTPUT", response.content,
                                      content_type=response.headers.get("Content-Type", "image/png"))
            else:
                response.encoding = "utf-8"
                await Actor.set_value("OUTPUT", response.text, content_type=response.headers.get("Content-Type", "text/html"))
            await Actor.set_value("ERRORS", [{"url": url, "error": error, "origin_status": gone}])
            await Actor.set_status_message(
                f"0 results; the page does not exist (HTTP {gone}), not charged - see the ERRORS record")
            return
        await Actor.set_value("ERRORS", [])

        if response is None or response.status_code != 200:
            status = response.status_code if response is not None else "no response"
            body = response.text[:500] if response is not None else ""
            await Actor.set_status_message(
                f"Failed after {max_attempts} attempts: HTTP {status} - {body[:300]}", is_terminal=True)
            raise Exception(f"❌ ScrapeUnblocker failed after {max_attempts} attempts. Final status code: {status}. Response: {body}")

        if screenshot:
            content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if content_type not in SCREENSHOT_TYPES:
                error = f"The API answered with {content_type or 'no content type'} instead of a screenshot."
                await Actor.set_status_message(error, is_terminal=True)
                raise Exception(f"❌ {error}")
            # The API may return a JPEG for a PNG request (a PNG over its size limit).
            image_format, key = SCREENSHOT_TYPES[content_type]
            store = await Actor.open_key_value_store()
            await store.set_value(key, response.content, content_type=content_type)
            item = {
                "url": url,
                "screenshot_url": await store.get_public_url(key),
                "format": image_format,
                "width": header_int(response, "X-Screenshot-Width"),
                "height": header_int(response, "X-Screenshot-Height"),
                "clipped": (response.headers.get("X-Screenshot-Clipped") or "").lower() == "true",
            }
            await Actor.set_value("OUTPUT", json.dumps(item, ensure_ascii=False),
                                  content_type="application/json")
            await Actor.push_data(item)
            print(f"✅ Screenshot {item['width']}x{item['height']} {image_format} saved as {key}")
        elif capture_xhr:
            # API returns { "html", "xhr": [...], "xhr_truncated", "proxy" }.
            payload = response.json()
            item = {
                "url": url,
                "xhr": payload.get("xhr") or [],
                "xhr_truncated": bool(payload.get("xhr_truncated")),
                "html": payload.get("html"),
            }
            await Actor.set_value("OUTPUT", json.dumps(item, ensure_ascii=False),
                                  content_type="application/json")
            await Actor.push_data(item)
            print(f"✅ Captured {len(item['xhr'])} API call(s) matching {capture_xhr!r}")
        elif list_elements:
            # API returns { "url", "count", "elements": [...] }.
            payload = response.json()
            await Actor.set_value("OUTPUT", json.dumps(payload, ensure_ascii=False), content_type="application/json")
            await Actor.push_data(payload)
        elif parsed_data:
            # API returns { "data": <parsed JSON, shape varies by page type> }.
            payload = response.json()
            data = payload.get("data", payload)

            if isinstance(payload, dict) and payload.get("data_extracted") is False:
                # The page rendered but held no structured data. The API still
                # answers 200 with the rendered page, billed like an HTML fetch,
                # so the result keeps that HTML and says nothing was extracted.
                item = {
                    "url": url,
                    "data": data,
                    "data_extracted": False,
                    "detail": payload.get("detail"),
                    "html": payload.get("html"),
                }
                print("⚠️ No structured data could be extracted; returning the rendered HTML.")
                await Actor.set_value("OUTPUT", json.dumps(item, ensure_ascii=False),
                                      content_type="application/json")
                await Actor.push_data(item)
                await Actor.set_status_message(
                    "1 result; no structured data on the page - the rendered HTML is in the html field")
                return

            await Actor.set_value("OUTPUT", json.dumps(data, ensure_ascii=False), content_type="application/json")

            # Push the parsed JSON as a single dataset item under a stable "data"
            # key (matches the README contract and lets the dataset schema render
            # it as an Object field). Nesting also avoids spreading a non-dict
            # (the parsed payload can be a list).
            await Actor.push_data({"url": url, "data": data})
        elif markdown:
            # The page as Markdown (text/markdown), billed like HTML.
            response.encoding = "utf-8"
            text = response.text
            await Actor.set_value("OUTPUT", text, content_type="text/markdown; charset=utf-8")
            await Actor.push_data({
                "url": url,
                "markdown": text,
            })
        else:
            response.encoding = "utf-8"
            html = response.text

            # Save to Key-Value Store (OUTPUT is what run-sync returns)
            await Actor.set_value("OUTPUT", html, content_type="text/html")

            # Push data to the Dataset
            await Actor.push_data({
                "url": url,
                "html": html,
            })

if __name__ == "__main__":
    asyncio.run(main())
