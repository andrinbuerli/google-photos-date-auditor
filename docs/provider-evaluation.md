# Google Photos access: evaluation and provider choice

Evaluated in December 2026 by reading each project's source.

## The official Library API is not an option

Since 2025-03-31 the Google Photos Library API only returns media items that the calling
app created itself (`photoslibrary.readonly.appcreateddata`). The Picker API lets a user hand
over individual items interactively. Neither can enumerate an existing personal library or change
the capture time of photos uploaded by other apps. So every tool that audits an existing library
uses the private web API that photos.google.com itself calls (`/_/PhotosUi/data/batchexecute`),
authenticated with the cookies of a signed-in browser session.

## Candidates

| | gpwc ([xob0t/google_photos_web_client](https://github.com/xob0t/google_photos_web_client)) | Google Photos Toolkit ([xob0t/Google-Photos-Toolkit](https://github.com/xob0t/Google-Photos-Toolkit)) | `google-photos-mcp` ([PyPI](https://pypi.org/project/google-photos-mcp/)) |
|---|---|---|---|
| Form | Python library (`requests`, `lxml`) | Browser userscript (TypeScript) | MCP server (Python ≥ 3.12, FastMCP, curl-cffi, Playwright) |
| Licence | MIT | MIT | MIT |
| Maintenance | Last commit 2026-06-04 (multi-account support) | Very active: v3.3.1, 2026-12-04, with tests | Active: v0.16.3, 2026-12-05 |
| Auth | Netscape `cookies.txt` of a signed-in session; `account_index` for `/u/N/` | Runs inside the signed-in browser tab | Exported browser session snapshot (cookies plus captured headers) |
| List library incl. archive | `GetLibraryPageByTakenDate` (`lcxiM`, `source="both"`) | `getItemsByTakenDate` (same RPC) | Yes (search/list) |
| Filenames without download | `GetBatchMediaInfo` (`EWgK9e`) | `getBatchMediaInfo` (same RPC) | Yes |
| Set capture time | `SetItemTimestamp` (`DaSgWe`) | `setItemsTimestamp` (same RPC); also a "set date from filename" action | **No.** Its README says nothing "edits" a photo |
| Usable from a CLI | Yes | No (needs a browser) | Only as an MCP server, not as a library |

## Decision

**gpwc**, pinned to commit `651aa268d50529cb6128c8a42c9cd4ce668f2189` in `pyproject.toml`
(it is not on PyPI). It is the only candidate that is a Python library and exposes all three
operations the tool needs. Its payload classes and parser are used as they are; nothing was
reverse-engineered for this project.

GPTK is the reference implementation for wire semantics, because it is the most actively used
and tested client of the same RPCs:

* **Units of `DaSgWe`.** gpwc's docstring says the timestamp is in milliseconds. GPTK, which is
  in active use, sends `Math.floor(ms / 1000)` for the timestamp and the offset in seconds. This
  project follows GPTK (seconds) and verifies every write by reading it back, so a unit
  mismatch would show up as a failed verification and stop the run after one item.
* **Read units.** `lcxiM` and `EWgK9e` return the timestamp and the timezone offset in
  milliseconds. Both clients agree on this.
* **Pagination.** Request with `(page_id, last_item_timestamp − 1)` until there is no
  `next_page_id`. An empty page in the middle of a listing is an error, not the end of the
  library (GPTK `assertNotMidListGap`).
* **Write acknowledgement.** A successful write returns a non-empty payload. An empty payload
  means the write was rejected, for example because the account does not own the item. gpwc
  exposes this as `ApiResponse.success`.

Changes made around gpwc, all in `providers/google_photos.py`:

* gpwc's session has no request timeout and retries hidden in urllib3. Its session is swapped
  for one with a timeout and no hidden retries, before gpwc's first request (an override of
  `Client.get_global_data`). Retries, backoff and `Retry-After` handling live in the
  provider-independent `ResilientProvider`.
* Each worker thread gets its own copy of the client with its own pooled `requests.Session`.
* gpwc is built with `log_level="WARNING"`, so it does not log the account e-mail.

The provider interface (`providers/base.py`) isolates all of this. A different backend, such as
a future official API or a browser-automation backend, only has to implement
`list_library_page`, `get_details`, `set_capture_time` and `item_url`.

## Risks of the unofficial API

* Undocumented RPCs can change or disappear without notice. The tool fails closed: malformed
  responses become errors, never guessed values, and every write is verified.
* Automated access may conflict with Google's terms of service. Use the tool only with your own
  account and at a modest request rate. The default is 2 requests per second.
* The cookies grant full access to the Google account, not just to Photos. See the README's
  security section.
