"""Public Ninehire job pages. No application form submission or script execution."""
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from app.collectors.base import CollectorError, StructuralDriftError
from app.models import SourceItem
from app.pipeline.fr_eu import candidate
from app.pipeline.candidates import config
from app.utils.dates import parse_datetime_text
from app.utils.text import clean_text

AGENT = "RecruitingRadar/1.0"


def detail_lines(soup):
    for node in soup.select("script, style, nav, footer, header"):
        node.decompose()
    for node in soup.select("br"):
        node.replace_with("\n")
    for node in soup.select("p, li, h1, h2, h3, h4, tr, div"):
        node.insert_before("\n")
        node.insert_after("\n")
    for cell in soup.select("th, td"):
        cell.insert_after(" ")
    return clean_text(soup.get_text())


def posting_links(soup, root):
    links = {}
    for anchor in soup.select("a[href]"):
        url = urlsplit(urljoin(root, anchor["href"]))
        match = re.fullmatch(r"/job_posting/([A-Za-z0-9_-]+)/?", url.path)
        if not match or url.scheme != "https" or url.netloc != urlsplit(root).netloc:
            continue
        links[match[1]] = (urljoin(root, match[0]), clean_text(anchor.get_text(" ", strip=True)))
    if not links:
        raise StructuralDriftError("Ninehire listing missing")
    return links


def parse_detail(soup, company, key, url, title, stamp):
    heading = soup.select_one("h1")
    if heading:
        title = heading.get_text(" ", strip=True)
    content = soup.select_one('[class*="PageLayout__PageContent"], main, article') or soup
    body = detail_lines(content)
    complete = bool(heading and len(body) >= 40 and re.search(
        r"담당\s*업무|주요\s*업무|이런 일|수행\s*업무|자격\s*요건|지원\s*자격|이런 분|필수\s*요건", body))
    closed = bool(re.search(r"모집\s*종료|채용\s*종료|마감된 공고|접수\s*종료", body))
    open_post = bool(re.search(r"지원하기|상시 모집|채용 시 마감|접수 중", body))
    location = re.search(r"근무지\s*[:：]?\s*([^\n]+)", body)
    employment = re.search(r"인턴|계약직|정규직|체험형", title + "\n" + body[:150])
    def date_field(label):
        match = re.search("(?:" + label + r")\s*[:：]?\s*(20\d{2}[./-]\d{1,2}[./-]\d{1,2})", body)
        return parse_datetime_text(match[1]) if match else None
    posted = date_field(r"등록일|게시일|공고일")
    deadline = date_field(r"접수\s*마감|지원\s*마감|마감일")
    applications = [url]
    for a in content.select("a[href]"):
        if a.get_text(strip=True) == "지원하기":
            target = urlsplit(urljoin(url, a["href"]))
            if target.scheme == "https" and target.netloc == urlsplit(url).netloc:
                applications.append(target._replace(query="", fragment="").geturl())
    return SourceItem(source="company", source_id=f"{company['employer_id']}:{key}", source_url=url,
                      company_raw=company["aliases"][0], title_raw=title, body_text=body,
                      discovered_at=stamp, posted_at=posted, deadline=deadline,
                      active=False if closed else True if complete and (open_post or deadline) else None,
                      raw_metadata={"application_urls": applications, "detail_source": "ninehire",
                                    "official_source": True, "fr_eu_only": True, "detail_complete": complete,
                                    "location": location[1].strip() if location else None,
                                    "employment_type": employment[0] if employment else None,
                                    "role_sections": bool(re.search(r"담당\s*업무|이런 일|주요\s*업무", body)),
                                    **({} if complete else {"detail_error": "incomplete Ninehire detail"})})


async def collect(collector, company, known_ids, refresh_ids, initial):
    root = company["ninehire"]
    host = urlsplit(root)
    if host.scheme != "https" or not host.hostname.endswith(".ninehire.site"):
        raise CollectorError("Invalid Ninehire host")
    async def fetch(url):
        response = await collector._client.get(url, headers={"User-Agent": AGENT}, follow_redirects=False)
        response.raise_for_status()
        return response.text

    robots = RobotFileParser()
    rules = await fetch(f"https://{host.netloc}/robots.txt")
    if not re.search(r"(?im)^user-agent\s*:", rules):
        raise CollectorError("Ninehire robots policy unavailable")
    robots.parse(rules.splitlines())
    if not robots.can_fetch(AGENT, root):
        raise CollectorError("Ninehire listing disallowed")
    links = posting_links(collector.soup(await fetch(root)), root)
    collector.pages_scanned += 1
    collector.postings_scanned += len(links)
    output = []
    collector.fr_search_count = getattr(collector, "fr_search_count", 0) + 1
    for key, (url, title) in links.items():
        sid = f"{company['employer_id']}:{key}"
        if sid in known_ids and sid not in refresh_ids:
            continue
        if sid not in refresh_ids and not candidate(title, company["aliases"][0]):
            continue
        if not robots.can_fetch(AGENT, url):
            continue
        if collector.fr_details >= collector.settings.discovery_max_details:
            collector.fr_budget_delay = 1
            break
        collector.fr_details += 1
        collector.detail_fetches += 1
        stamp = datetime.now(timezone.utc)
        try:
            soup = collector.soup(await fetch(url))
        except Exception as error:
            collector.errors.append(f"Ninehire detail: {type(error).__name__}")
            collector.detail_failures += 1
            if getattr(getattr(error, "response", None), "status_code", None) in (401, 403, 429):
                break
            continue
        item = parse_detail(soup, company, key, url, title, stamp)
        if not item.raw_metadata["detail_complete"]:
            collector.detail_failures += 1
            collector.errors.append("Ninehire detail incomplete")
        if initial or not item.posted_at or item.posted_at < stamp - timedelta(days=config("fr_eu")["backfill_days"]):
            item.raw_metadata.update(historical=True, fr_eu_initial=True)
        output.append(item)
    return output
