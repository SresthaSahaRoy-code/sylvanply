import os
import re
import time
import requests
import pytest
from collections import Counter
from urllib.parse import urlparse

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from webdriver_manager.chrome import ChromeDriverManager
from spellchecker import SpellChecker


SYLVAN_URL = "https://sylvanply.com/"
REPORT_DIR = "reports"
SUMMARY_PATH = os.path.join(REPORT_DIR, "sylvanply_summary.txt")
WORDS_PATH = os.path.join(REPORT_DIR, "sylvanply_words.txt")
GRAMMAR_PATH = os.path.join(REPORT_DIR, "sylvanply_grammar.txt")
LINKS_PATH = os.path.join(REPORT_DIR, "sylvanply_links.txt")


def _headless_chrome():
    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--window-size=1920,1080")
    # Helps some sites render fonts/content in headless
    opts.add_argument("--force-color-profile=srgb")
    return webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=opts)


def _is_http_url(href: str) -> bool:
    if not href:
        return False
    href = href.strip()
    if href.startswith(("mailto:", "tel:", "javascript:", "#")):
        return False
    parsed = urlparse(href)
    return parsed.scheme in ("http", "https")


def _normalize_words(visible_text: str):
    # Keep words with letters and apostrophes (don’t → dont), ignore numbers and symbols
    words = re.findall(r"\b[A-Za-z']+\b", visible_text)
    # Normalize to lowercase and strip leading/trailing apostrophes
    norm = [w.lower().strip("'") for w in words if w.strip("'")]
    return norm


def _collect_page(driver, url):
    driver.get(url)
    # simple wait for content (replace with explicit waits if needed)
    time.sleep(5)
    elements = driver.find_elements(By.XPATH, "//*")

    # Gather visible text
    chunks = []
    for e in elements:
        try:
            if e.is_displayed():
                txt = e.text
                if txt and txt.strip():
                    chunks.append(txt)
        except Exception:
            # Some elements can become stale; ignore
            pass
    visible_text = " ".join(chunks)

    # Gather links
    links = []
    anchors = driver.find_elements(By.TAG_NAME, "a")
    for a in anchors:
        try:
            href = a.get_attribute("href")
            if href:
                links.append(href.strip())
        except Exception:
            pass

    # Deduplicate, preserve order
    seen = set()
    dedup_links = []
    for l in links:
        if l not in seen:
            seen.add(l)
            dedup_links.append(l)

    return visible_text, dedup_links


def _check_links(links):
    headers = {"User-Agent": "Mozilla/5.0"}
    ok_links, broken_links = 0, 0
    out_lines = []
    for link in links:
        if not _is_http_url(link):
            # Skip and don’t count
            continue
        try:
            r = requests.head(link, allow_redirects=True, timeout=12, headers=headers)
            status = r.status_code
            # Some servers block HEAD; if 405/403/401, try GET light
            if status in (401, 403, 405) or status >= 500:
                try:
                    rg = requests.get(link, allow_redirects=True, timeout=15, headers=headers)
                    status = rg.status_code
                except Exception as eg:
                    status = None
                    out_lines.append(f"⚠️ {link} → Error (GET): {eg}")
            if status is None:
                broken_links += 1
                continue
            if status >= 400:
                broken_links += 1
                out_lines.append(f"❌ {link} → Broken (Status {status})")
            else:
                ok_links += 1
                out_lines.append(f"✅ {link} → OK (Status {status})")
        except Exception as e:
            broken_links += 1
            out_lines.append(f"⚠️ {link} → Error: {e}")
    return ok_links, broken_links, out_lines


def _spellcheck(unique_words):
    spell = SpellChecker()
    # You can whitelist known brand/proper nouns to reduce false positives
    whitelist = {
        "sylvan", "ply", "sylvanply", "plywood", "blockboard", "flushdoor", "iso",
        "mr", "bwr", "calibrated", "gurjan", "calibration", "laminate", "laminates"
    }
    # Ignore very short words (like 'a', 'i'); keep them if you want absolute completeness
    filtered = [w for w in unique_words if len(w) > 1 and w not in whitelist]
    misspelled = spell.unknown(filtered)

    lines = []
    for w in unique_words:  # preserve user’s request: list ALL unique words ✅/❌
        if w in misspelled:
            suggestion = spell.correction(w)
            lines.append(f"❌ {w} → Suggestion: {suggestion}")
        else:
            lines.append(f"✅ {w}")
    return lines, misspelled


def _grammar_check(full_text: str):
    """
    Uses LanguageTool public API. Be mindful of rate limits.
    """
    api_url = "https://api.languagetool.org/v2/check"
    data = {"text": full_text, "language": "en-US"}
    issues = []
    try:
        resp = requests.post(api_url, data=data, timeout=25)
        if resp.status_code == 200:
            matches = resp.json().get("matches", [])
            for m in matches:
                msg = m.get("message", "")
                replacements = [r.get("value", "") for r in m.get("replacements", [])][:3]
                context = m.get("context", {}).get("text", "")
                offset = m.get("context", {}).get("offset", 0)
                length = m.get("context", {}).get("length", 0)
                fragment = context
                if fragment and length > 0:
                    try:
                        frag = fragment[offset:offset+length]
                    except Exception:
                        frag = fragment
                else:
                    frag = context or ""
                if replacements:
                    issues.append(f"❌ {frag} → {msg} | Suggestion(s): {', '.join(replacements)}")
                else:
                    issues.append(f"❌ {frag} → {msg}")
        else:
            issues.append(f"⚠️ Grammar API error (Status {resp.status_code})")
    except Exception as e:
        issues.append(f"⚠️ Grammar check failed: {e}")

    if not issues:
        issues.append("✅ No grammar issues found.")
    return issues


@pytest.mark.functional
def test_sylvanply_homepage_quality():
    # Ensure report dir
    os.makedirs(REPORT_DIR, exist_ok=True)

    # 1) Browser collection
    driver = _headless_chrome()
    try:
        full_text, links = _collect_page(driver, SYLVAN_URL)
    finally:
        driver.quit()

    # 2) Words (unique, normalized)
    all_words = _normalize_words(full_text)
    unique_words = sorted(set(all_words))
    word_freq = Counter(all_words)

    # 3) Spelling report
    word_lines, misspelled = _spellcheck(unique_words)

    # 4) Grammar report
    grammar_lines = _grammar_check(full_text)

    # 5) Link checks
    ok_links, broken_links, link_lines = _check_links(links)

    # 6) Write the detailed files the way you requested
    with open(WORDS_PATH, "w", encoding="utf-8") as f:
        f.write("🔤 WORDS CHECK (Unique words only; ✅ right, ❌ wrong)\n")
        f.write("=" * 80 + "\n")
        for line in word_lines:
            f.write(line + "\n")

    with open(GRAMMAR_PATH, "w", encoding="utf-8") as f:
        f.write("🧠 GRAMMAR SUGGESTIONS\n")
        f.write("=" * 80 + "\n")
        for line in grammar_lines:
            f.write(line + "\n")

    with open(LINKS_PATH, "w", encoding="utf-8") as f:
        f.write("🔗 LINK CHECK RESULTS\n")
        f.write("=" * 80 + "\n")
        for line in link_lines:
            f.write(line + "\n")

    # 7) Summary file (handy snapshot)
    with open(SUMMARY_PATH, "w", encoding="utf-8") as f:
        f.write("🌐 WEBSITE QUALITY SUMMARY\n")
        f.write(f"URL: {SYLVAN_URL}\n")
        f.write("=" * 80 + "\n\n")
        f.write("📊 COUNTS\n")
        f.write("-" * 80 + "\n")
        f.write(f"📝 Total Words (tokens): {len(all_words)}\n")
        f.write(f"📝 Unique Words: {len(unique_words)}\n")
        f.write(f"🔤 Misspelled Unique Words: {len(misspelled)}\n")
        f.write(f"🧠 Grammar Issues: {0 if grammar_lines == ['✅ No grammar issues found.'] else len(grammar_lines)}\n")
        f.write(f"🔗 Total Links Found: {len(links)} (HTTP/HTTPS only counted in results)\n")
        f.write(f"✅ Working Links: {ok_links}\n")
        f.write(f"❌ Broken/Error Links: {broken_links}\n")
        f.write("\n")
        f.write("📁 Detailed files:\n")
        f.write(f" - {WORDS_PATH}\n")
        f.write(f" - {GRAMMAR_PATH}\n")
        f.write(f" - {LINKS_PATH}\n")

    # 8) Assertions so the test is meaningful in CI (tune thresholds as desired)
    # You can relax/tighten these:
    assert len(unique_words) > 50, "Unexpectedly few words scraped."
    assert ok_links >= 1, "No working links detected."
    # Do not fail the test on grammar/spelling by default; comment these in if you want a strict gate:
    # assert len(misspelled) == 0, "Misspellings found."
    # assert grammar_lines == ["✅ No grammar issues found."], "Grammar issues found."

    print(f"\n📄 Reports written to: {REPORT_DIR}")
    print(f" - {SUMMARY_PATH}")
    print(f" - {WORDS_PATH}")
    print(f" - {GRAMMAR_PATH}")
    print(f" - {LINKS_PATH}")

