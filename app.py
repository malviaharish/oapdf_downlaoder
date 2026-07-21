import streamlit as st
import requests
import re
import io
import zipfile
import tarfile

st.set_page_config(page_title="Open Access Article Downloader", layout="wide")

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; OA-Downloader/1.0)"}


# ---------- ID parsing ----------
def parse_ids(raw_text):
    tokens = re.split(r'[,\n\r\t;]+', raw_text)
    seen = set()
    out = []
    for t in tokens:
        t = t.strip()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def classify_id(raw):
    s = raw.strip()
    s_clean = re.sub(r'^https?://(dx\.)?doi\.org/', '', s, flags=re.IGNORECASE)

    if re.match(r'^PMC\d+$', s, re.IGNORECASE):
        return "pmcid", s.upper()

    m = re.search(r'ncbi\.nlm\.nih\.gov/pmc/articles/(PMC\d+)', s, re.IGNORECASE)
    if m:
        return "pmcid", m.group(1).upper()

    m = re.search(r'pubmed\.ncbi\.nlm\.nih\.gov/(\d+)', s, re.IGNORECASE)
    if m:
        return "pmid", m.group(1)

    if re.match(r'^\d+$', s):
        return "pmid", s

    if re.match(r'^10\.\d{4,9}/\S+$', s_clean):
        return "doi", s_clean

    return "unknown", s


# ---------- ID resolution via NCBI ID Converter ----------
def resolve_ids(id_list):
    resolved = {}
    batch_size = 200
    for i in range(0, len(id_list), batch_size):
        batch = id_list[i:i + batch_size]
        url = "https://www.ncbi.nlm.nih.gov/pmc/utils/idconv/v1.0/"
        try:
            r = requests.get(url, params={"ids": ",".join(batch), "format": "json"},
                              headers=HEADERS, timeout=20)
            if r.status_code == 200:
                data = r.json()
                for rec in data.get("records", []):
                    key = rec.get("requested-id") or rec.get("pmid") or rec.get("pmcid") or rec.get("doi")
                    if key:
                        resolved[key] = rec
        except Exception:
            pass
    return resolved


# ---------- Source lookups ----------
def europepmc_lookup(pmid=None, pmcid=None, doi=None):
    if pmid:
        query = f"EXT_ID:{pmid} AND SRC:MED"
    elif pmcid:
        query = f"PMCID:{pmcid}"
    elif doi:
        query = f"DOI:{doi}"
    else:
        return None
    url = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
    try:
        r = requests.get(url, params={"query": query, "format": "json", "resultType": "core"},
                          headers=HEADERS, timeout=20)
        if r.status_code == 200:
            results = r.json().get("resultList", {}).get("result", [])
            if results:
                return results[0]
    except Exception:
        pass
    return None


def europepmc_fulltext_xml(pmcid):
    # Per https://europepmc.org/RestfulWebService — fullTextXML is only available
    # for the Open Access subset, via the source/id path (source PMC for PMCIDs).
    url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/PMC/{pmcid}/fullTextXML"
    try:
        r = requests.get(url, headers=HEADERS, timeout=30)
        if r.status_code == 200 and r.content.strip().startswith(b"<"):
            return r.content
    except Exception:
        pass
    return None


def pmc_oa_tar_url(pmcid):
    url = "https://www.ncbi.nlm.nih.gov/pmc/utils/oa/oa.fcgi"
    try:
        r = requests.get(url, params={"id": pmcid}, headers=HEADERS, timeout=20)
        if r.status_code == 200:
            m = re.search(r'href="([^"]+\.tar\.gz)"', r.text)
            if m:
                return m.group(1).replace("ftp://ftp.ncbi.nlm.nih.gov", "https://ftp.ncbi.nlm.nih.gov")
    except Exception:
        pass
    return None


def openalex_pdf_url(doi):
    url = f"https://api.openalex.org/works/https://doi.org/{doi}"
    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        if r.status_code == 200:
            data = r.json()
            oa = data.get("open_access", {})
            if oa.get("oa_url"):
                return oa["oa_url"]
            best = data.get("best_oa_location") or {}
            if best.get("pdf_url"):
                return best["pdf_url"]
            for loc in data.get("locations", []) or []:
                if loc.get("pdf_url"):
                    return loc["pdf_url"]
    except Exception:
        pass
    return None


def unpaywall_pdf_url(doi, email):
    url = f"https://api.unpaywall.org/v2/{doi}"
    try:
        r = requests.get(url, params={"email": email}, headers=HEADERS, timeout=20)
        if r.status_code == 200:
            data = r.json()
            best = data.get("best_oa_location")
            if best and best.get("url_for_pdf"):
                return best["url_for_pdf"]
            for loc in data.get("oa_locations", []) or []:
                if loc.get("url_for_pdf"):
                    return loc["url_for_pdf"]
                if loc.get("url"):
                    return loc["url"]
    except Exception:
        pass
    return None


# ---------- Download helpers ----------
def download_pdf_bytes(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=40, stream=True, allow_redirects=True)
        if r.status_code == 200:
            content = r.content
            content_type = r.headers.get("Content-Type", "").lower()
            if "pdf" in content_type or content[:4] == b"%PDF":
                return content
    except Exception:
        pass
    return None


def download_from_tar_gz(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=60, stream=True)
        if r.status_code == 200:
            buf = io.BytesIO(r.content)
            with tarfile.open(fileobj=buf, mode="r:gz") as tar:
                for member in tar.getmembers():
                    if member.name.lower().endswith(".pdf"):
                        f = tar.extractfile(member)
                        if f:
                            return f.read()
    except Exception:
        pass
    return None


# ---------- Pipeline ----------
def process_id(raw_id, email):
    result = {"input": raw_id, "pmid": None, "pmcid": None, "doi": None,
              "title": None, "source": None, "status": "Not found",
              "pdf_bytes": None, "file_ext": "pdf", "is_oa": None}

    id_type, value = classify_id(raw_id)
    if id_type == "pmid":
        result["pmid"] = value
    elif id_type == "pmcid":
        result["pmcid"] = value
    elif id_type == "doi":
        result["doi"] = value

    conv_key = result["pmid"] or result["pmcid"] or result["doi"] or raw_id
    resolved = resolve_ids([conv_key])
    rec = resolved.get(conv_key) or (list(resolved.values())[0] if resolved else None)
    if rec:
        result["pmid"] = result["pmid"] or rec.get("pmid")
        result["pmcid"] = result["pmcid"] or rec.get("pmcid")
        result["doi"] = result["doi"] or rec.get("doi")

    # Europe PMC RESTful API (search module) — metadata + isOpenAccess flag.
    # Per europepmc.org/developers, full text (any protocol) is only available
    # for the ~3.2M-article Open Access subset, not the full 6.4M full-text set.
    epmc = europepmc_lookup(pmid=result["pmid"], pmcid=result["pmcid"], doi=result["doi"])
    if epmc:
        result["title"] = epmc.get("title")
        result["pmid"] = result["pmid"] or epmc.get("pmid")
        result["pmcid"] = result["pmcid"] or epmc.get("pmcid")
        result["doi"] = result["doi"] or epmc.get("doi")
        result["is_oa"] = epmc.get("isOpenAccess") == "Y"

    # 1. PMC OA Service (NCBI FTP OA package) — real PDF, only for OA subset.
    if result["pmcid"]:
        tar_url = pmc_oa_tar_url(result["pmcid"])
        if tar_url:
            pdf = download_from_tar_gz(tar_url)
            if pdf:
                result.update(source="PMC OA", status="Downloaded", pdf_bytes=pdf, file_ext="pdf")
                return result

    # 2. OpenAlex — real PDF.
    if result["doi"]:
        url = openalex_pdf_url(result["doi"])
        if url:
            pdf = download_pdf_bytes(url)
            if pdf:
                result.update(source="OpenAlex", status="Downloaded", pdf_bytes=pdf, file_ext="pdf")
                return result

    # 3. Unpaywall — real PDF.
    if result["doi"] and email:
        url = unpaywall_pdf_url(result["doi"], email)
        if url:
            pdf = download_pdf_bytes(url)
            if pdf:
                result.update(source="Unpaywall", status="Downloaded", pdf_bytes=pdf, file_ext="pdf")
                return result

    # 4. Europe PMC RESTful API fullTextXML — last resort, XML not PDF, and
    # only attempted when Europe PMC itself flags the article as Open Access.
    if result["pmcid"] and result["is_oa"] is not False:
        xml = europepmc_fulltext_xml(result["pmcid"])
        if xml:
            result.update(source="Europe PMC (XML)", status="Downloaded", pdf_bytes=xml, file_ext="xml")
            return result

    result["status"] = "No OA content found"
    return result


# ---------- UI ----------
st.title("Open Access Article Downloader")
st.caption("Paste PubMed IDs, PMCIDs, or DOIs (one per line or comma-separated). "
           "Sources tried in order: PMC OA → OpenAlex → Unpaywall → Europe PMC (fullTextXML, OA subset only).")

with st.sidebar:
    email = st.text_input("Email (required by Unpaywall)", value="")
    st.markdown("---")
    st.markdown(
        "**Accepted formats**\n"
        "- PMID: `27231658`\n"
        "- PMCID: `PMC4878385`\n"
        "- DOI: `10.7717/peerj.2036`\n"
        "- PubMed / PMC URLs also accepted"
    )

raw_text = st.text_area(
    "Paste IDs",
    height=200,
    placeholder="27231658\n30701139\n10.1371/journal.pone.0128333\nPMC4470922",
)

run = st.button("Fetch & Download", type="primary")

if "results" not in st.session_state:
    st.session_state.results = []

if run:
    ids = parse_ids(raw_text)
    if not ids:
        st.warning("Paste at least one ID.")
    else:
        st.session_state.results = []
        total = len(ids)
        status_box = st.empty()
        progress = st.progress(0, text="Starting...")
        downloaded_count = 0
        for i, rid in enumerate(ids):
            progress.progress(i / total, text=f"Processing {rid} ({i + 1}/{total})")
            res = process_id(rid, email)
            st.session_state.results.append(res)
            if res["status"] == "Downloaded":
                downloaded_count += 1
            status_box.metric("Downloaded", f"{downloaded_count} / {total}")
        progress.progress(1.0, text="Done")

if st.session_state.results:
    results = st.session_state.results
    ok = [r for r in results if r["status"] == "Downloaded"]
    total = len(results)
    st.subheader(f"Results: {len(ok)}/{total} downloaded")
    c1, c2, c3 = st.columns(3)
    c1.metric("Total requested", total)
    c2.metric("Downloaded", len(ok))
    c3.metric("Failed", total - len(ok))

    table_rows = [{
        "Input": r["input"],
        "PMID": r["pmid"] or "",
        "PMCID": r["pmcid"] or "",
        "DOI": r["doi"] or "",
        "Title": (r["title"] or "")[:80],
        "Source": r["source"] or "",
        "Status": r["status"],
    } for r in results]
    st.dataframe(table_rows, use_container_width=True)

    if ok:
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for r in ok:
                safe_name = (r["doi"] or r["pmcid"] or r["pmid"] or r["input"]).replace("/", "_")
                zf.writestr(f"{safe_name}.{r['file_ext']}", r["pdf_bytes"])
        zip_buf.seek(0)
        st.download_button("Download all as ZIP", data=zip_buf, file_name="articles.zip", mime="application/zip")

        st.markdown("**Individual downloads**")
        for r in ok:
            safe_name = (r["doi"] or r["pmcid"] or r["pmid"] or r["input"]).replace("/", "_")
            mime = "application/pdf" if r["file_ext"] == "pdf" else "application/xml"
            st.download_button(
                label=f"{safe_name}.{r['file_ext']} ({r['source']})",
                data=r["pdf_bytes"],
                file_name=f"{safe_name}.{r['file_ext']}",
                mime=mime,
                key=f"dl_{safe_name}",
            )
