---
name: autonomous-file-research-download
description: >-
  Autonomous background file research and download workflow for Black Cyber AI.
  Use whenever the user asks in natural language to find, locate, research,
  download, and save downloadable files (PDF, DOC, DOCX, XLS, XLSX, PPT, PPTX,
  ZIP, RAR, CSV, TXT, images, software packages, datasets, etc.) from online
  sources into a specified local folder silently in the background.
---

# Autonomous File Research & Download

Independently locate trustworthy publicly accessible files online, download
them silently in the background, save them directly into the user's exact
target folder, and verify every saved file before reporting completion.

**Zero-UI Rule:** This is purely a background agent skill. Do not open UI
panels, add buttons, or prompt the user with intermediate progress chatter.

---

## When to Activate

Activate this skill whenever the user asks Black Cyber AI to find/search for
downloadable files online and save them locally, for example:
- `"Find MP Board Class 10 Mathematics previous-year question papers, download them, and save everything in D:\Study\Class 10\Maths."`
- `"Download the latest Python 3.12 PDF cheatsheet into Desktop/Reference."`
- `"Find public CSV datasets for air quality and save them in D:\Datasets."`

---

## Autonomous Background Execution Flow

### Running Inside Black Cyber AI (Asynchronous Background Agent)

Hand the complete task asynchronously to the registered `file_researcher`
background agent via `background_tasks`:

```python
background_tasks({
    "action": "start",
    "agent": "file_researcher",
    "deliver": "voice",
    "task": "<user request verbatim, preserving exact target folder, file types, and source constraints>"
})
```

Say at most one short acknowledgement that the background download task has
started, then let `core/tasks/engine.py` execute silently in the background.
Black Cyber AI notifies the user automatically ONLY when the task finishes,
fails, or genuinely requires missing essential input (such as missing target
folder confirmation or overwrite approval).

### Running Standalone / Scripted Research & Download

For direct verification or Antigravity orchestration, reuse the skill helper
script:

- Script: [research_and_download.py](./scripts/research_and_download.py)

```bash
python .agents/skills/autonomous-file-research-download/scripts/research_and_download.py \
  --query "MP Board Class 10 Mathematics previous year question papers" \
  --dest "D:\Study\Class 10\Maths" \
  --ext pdf \
  --max-files 5
```

---

## Step-by-Step Procedure Executed by the Skill

1. **Parse User Intent**:
   - Identify topic / exact filenames / subject / year / version criteria.
   - Identify allowed file types (PDF, DOC, DOCX, XLS, XLSX, PPT, PPTX, ZIP,
     RAR, CSV, TXT, PNG/JPG/WEBP/SVG, MSI/EXE/WHL/TAR.GZ, etc.).
   - Extract exact destination folder (`D:\Study\Class 10\Maths`, `downloads`,
     `desktop`, etc.). Ask only if no destination can be inferred at all and
     saving safely is ambiguous.
2. **Research Public Trusted Sources**:
   - Search with `search_web` using multiple clean search queries (preferring
     official boards, `.gov`, `.edu`, `.ac.`, `.org`, official GitHub releases,
     documentation mirrors).
   - Inspect promising pages using `extract_page_links` / `fetch_page`.
   - Prefer direct authoritative links; ignore spam/ad-farm/SEO-redirect junk.
3. **Access Control & Security Compliance**:
   - **Never** bypass logins, OTP/2FA, CAPTCHAs, subscriptions, or paywalls. If
     an authoritative source requires authentication or payment, stop targeting
     that protected URL and look for an official open mirror — or report plainly
     that manual sign-in is required.
   - Only access public `http://` and `https://` URLs (`core.tasks.web.check_url`
     blocks loopback/private/LAN URLs during background research).
4. **Download & Folder Management**:
   - Reuse `actions.file_controller.download_file` (or background `download_file`
     tool) to stream files into `.part` temp files inside the exact user folder.
   - Create missing destination folders cleanly (`mkdir(parents=True, exist_ok=True)`)
     when OS permissions allow (respecting OS core folder protections).
   - Preserve original filenames cleanly (`Content-Disposition` or URL basename,
     sanitized against invalid characters or path traversal).
   - **Never overwrite existing files without explicit user permission**: if a
     file with the exact same name already exists in the destination folder and
     overwrite was not approved, either skip/report the collision or ask before
     replacing (depending on helper flag `--skip-existing` / `--unique-copy`).
   - Retry transient network errors cleanly (up to bounded retries) before
     marking a candidate URL failed.
   - **Never** execute downloaded files automatically.
5. **Post-Download Verification (Mandatory)**:
   - Confirm each saved file exists on disk at its exact path.
   - Confirm file size `> 0` bytes.
   - Validate format signature / Content-Type sanity (e.g., verify PDFs actually
     start with `%PDF-` and ZIPs are valid ZIPs rather than disguised HTML
     login/404 pages!). Delete rejected corrupt/HTML-disguised temp files.
   - Never claim a file was downloaded unless disk verification passed.
6. **Silent Completion & Final Summary**:
   - Stay silent during intermediate steps (no spam popups or micro-prompts).
   - Report final result cleanly once complete: list exact verified saved paths,
     filenames, byte sizes, source URLs, and note any skipped/failed items.
