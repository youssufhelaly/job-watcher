"""In-page floating Review & Submit HUD banner and field highlighter.

Injected after Auto-Fill finishes so the user immediately sees:
  - How many fields were filled & whether Resume.pdf uploaded
  - Clickable jump links to every required field / CAPTCHA needing attention
  - Clear reminder that Auto-Fill NEVER clicks Submit

Uses strictly safe DOM APIs (createElement + textContent, zero innerHTML).
"""

from __future__ import annotations

import re
from typing import Any

from playwright.async_api import Frame, Page

_REVIEW_ID_RE = re.compile(r"^jw-rev-\d+$")

_REVIEW_STYLE_JS = r"""
() => {
  const STYLE_ID = '__job_watcher_autofill_style__';
  if (document.getElementById(STYLE_ID)) return;
  const st = document.createElement('style');
  st.id = STYLE_ID;
  st.textContent = `
    [data-jw-review="1"] {
      outline: 2.5px solid #f59e0b !important;
      outline-offset: 2px !important;
      border-radius: 6px !important;
    }
    @keyframes jwPulse {
      0% { box-shadow: 0 0 0 0 rgba(245, 158, 11, 0.7); }
      70% { box-shadow: 0 0 0 12px rgba(245, 158, 11, 0); }
      100% { box-shadow: 0 0 0 0 rgba(245, 158, 11, 0); }
    }
    .jw-pulse {
      animation: jwPulse 1.1s ease-out 2;
    }
  `;
  (document.head || document.documentElement).appendChild(st);
}
"""

_SCROLL_TO_REVIEW_JS = r"""
(reviewId) => {
  const el = document.querySelector(`[data-jw-review-id="${CSS.escape(reviewId)}"]`);
  if (!el) return false;
  el.scrollIntoView({ behavior: 'smooth', block: 'center' });
  el.classList.remove('jw-pulse');
  void el.offsetWidth;
  el.classList.add('jw-pulse');
  if (typeof el.focus === 'function') {
    try { el.focus({ preventScroll: true }); } catch (_) {}
  }
  return true;
}
"""

_OVERLAY_JS = r"""
(payload) => {
  const EXISTING_ID = '__job_watcher_autofill_hud__';
  const old = document.getElementById(EXISTING_ID);
  if (old) old.remove();

  // Inject minimal keyframe animation for pulse highlight
  const STYLE_ID = '__job_watcher_autofill_style__';
  if (!document.getElementById(STYLE_ID)) {
    const st = document.createElement('style');
    st.id = STYLE_ID;
    st.textContent = `
      [data-jw-review="1"] {
        outline: 2.5px solid #f59e0b !important;
        outline-offset: 2px !important;
        border-radius: 6px !important;
      }
      @keyframes jwPulse {
        0% { box-shadow: 0 0 0 0 rgba(245, 158, 11, 0.7); }
        70% { box-shadow: 0 0 0 12px rgba(245, 158, 11, 0); }
        100% { box-shadow: 0 0 0 0 rgba(245, 158, 11, 0); }
      }
      .jw-pulse {
        animation: jwPulse 1.1s ease-out 2;
      }
    `;
    document.head.appendChild(st);
  }

  const hud = document.createElement('div');
  hud.id = EXISTING_ID;
  Object.assign(hud.style, {
    position: 'fixed',
    top: '16px',
    right: '16px',
    zIndex: '2147483647',
    width: '340px',
    maxWidth: 'calc(100vw - 32px)',
    maxHeight: '80vh',
    overflowY: 'auto',
    background: '#0f172a',
    color: '#f8fafc',
    border: '1px solid #334155',
    borderRadius: '12px',
    boxShadow: '0 20px 40px rgba(0, 0, 0, 0.45)',
    fontFamily: '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
    fontSize: '13px',
    lineHeight: '1.45',
    padding: '14px 16px',
  });

  // Header row
  const header = document.createElement('div');
  Object.assign(header.style, {
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: '8px',
    marginBottom: '8px',
  });

  const titleWrap = document.createElement('div');
  const title = document.createElement('div');
  title.textContent = '\u26A1 Auto-Fill Ready — Review & Submit';
  Object.assign(title.style, { fontWeight: '700', fontSize: '14px', color: '#4ade80' });
  titleWrap.appendChild(title);

  if (payload.subtitle) {
    const sub = document.createElement('div');
    sub.textContent = payload.subtitle;
    Object.assign(sub.style, { fontSize: '12px', color: '#94a3b8', marginTop: '2px' });
    titleWrap.appendChild(sub);
  }
  header.appendChild(titleWrap);

  const btnGroup = document.createElement('div');
  Object.assign(btnGroup.style, { display: 'flex', gap: '4px', flexShrink: '0' });

  const minBtn = document.createElement('button');
  minBtn.type = 'button';
  minBtn.textContent = '\u2013';
  minBtn.title = 'Minimize';
  Object.assign(minBtn.style, {
    background: '#1e293b', color: '#cbd5e1', border: '1px solid #334155',
    borderRadius: '6px', width: '24px', height: '24px', cursor: 'pointer', fontWeight: '700',
  });

  const closeBtn = document.createElement('button');
  closeBtn.type = 'button';
  closeBtn.textContent = '\u00D7';
  closeBtn.title = 'Dismiss banner';
  Object.assign(closeBtn.style, {
    background: '#1e293b', color: '#cbd5e1', border: '1px solid #334155',
    borderRadius: '6px', width: '24px', height: '24px', cursor: 'pointer', fontWeight: '700',
  });
  closeBtn.onclick = () => hud.remove();
  btnGroup.appendChild(minBtn);
  btnGroup.appendChild(closeBtn);
  header.appendChild(btnGroup);
  hud.appendChild(header);

  const body = document.createElement('div');

  // Stats pills
  const stats = document.createElement('div');
  Object.assign(stats.style, {
    display: 'flex', flexWrap: 'wrap', gap: '6px', marginBottom: '10px',
  });

  const addPill = (text, bg, fg) => {
    const pill = document.createElement('span');
    pill.textContent = text;
    Object.assign(pill.style, {
      background: bg, color: fg, padding: '2px 8px',
      borderRadius: '999px', fontSize: '11.5px', fontWeight: '600',
    });
    stats.appendChild(pill);
  };

  addPill(`\u2713 ${payload.filledCount} filled`, '#064e3b', '#6ee7b7');
  addPill(
    payload.resumeUploaded ? '\uD83D\uDCC4 Resume uploaded' : '\u26A0 Resume not uploaded',
    payload.resumeUploaded ? '#064e3b' : '#78350f',
    payload.resumeUploaded ? '#6ee7b7' : '#fde68a',
  );
  if (payload.hasCaptcha) {
    addPill('\uD83E\uDDE9 CAPTCHA present', '#7c2d12', '#fdba74');
  }
  body.appendChild(stats);

  // Needs-review items
  const reviewItems = Array.isArray(payload.needsReview) ? payload.needsReview : [];
  if (reviewItems.length > 0) {
    const secTitle = document.createElement('div');
    secTitle.textContent = `\u26A0 Needs your input (${reviewItems.length}):`;
    Object.assign(secTitle.style, {
      fontWeight: '600', color: '#fbbf24', marginBottom: '6px', fontSize: '12.5px',
    });
    body.appendChild(secTitle);

    const list = document.createElement('div');
    Object.assign(list.style, { display: 'flex', flexDirection: 'column', gap: '5px', marginBottom: '10px' });

    reviewItems.slice(0, 12).forEach((item) => {
      const row = document.createElement('button');
      row.type = 'button';
      Object.assign(row.style, {
        textAlign: 'left',
        background: '#1e293b',
        border: '1px solid #475569',
        borderLeft: '3px solid #f59e0b',
        borderRadius: '6px',
        padding: '6px 8px',
        color: '#f1f5f9',
        cursor: item.reviewId ? 'pointer' : 'default',
        fontSize: '12px',
      });

      const lbl = document.createElement('div');
      lbl.textContent = item.label || 'Field';
      Object.assign(lbl.style, { fontWeight: '600' });
      row.appendChild(lbl);

      if (item.reason) {
        const rsn = document.createElement('div');
        rsn.textContent = item.reason;
        Object.assign(rsn.style, { fontSize: '11px', color: '#cbd5e1', marginTop: '2px' });
        row.appendChild(rsn);
      }

      if (item.reviewId) {
        row.onclick = () => {
          const el = document.querySelector(`[data-jw-review-id="${CSS.escape(item.reviewId)}"]`);
          if (el) {
            el.scrollIntoView({ behavior: 'smooth', block: 'center' });
            el.classList.remove('jw-pulse');
            void el.offsetWidth;
            el.classList.add('jw-pulse');
            if (typeof el.focus === 'function') {
              try { el.focus({ preventScroll: true }); } catch (_) {}
            }
          } else if (typeof window.__jwScrollToReviewField === 'function') {
            try { window.__jwScrollToReviewField(item.reviewId); } catch (_) {}
          }
        };
      }
      list.appendChild(row);
    });
    body.appendChild(list);
  } else {
    const okMsg = document.createElement('div');
    okMsg.textContent = 'All detected required fields are filled. Give the form a quick scan and click Submit.';
    Object.assign(okMsg.style, {
      background: '#052e16', border: '1px solid #166534', borderRadius: '8px',
      padding: '8px 10px', color: '#bbf7d0', fontSize: '12px', marginBottom: '10px',
    });
    body.appendChild(okMsg);
  }

  const footer = document.createElement('div');
  footer.textContent = 'Auto-Fill never submits automatically — click Submit on the page when ready.';
  Object.assign(footer.style, {
    fontSize: '11px', color: '#94a3b8', borderTop: '1px solid #1e293b', paddingTop: '8px',
  });
  body.appendChild(footer);

  hud.appendChild(body);

  let minimized = false;
  minBtn.onclick = () => {
    minimized = !minimized;
    body.style.display = minimized ? 'none' : 'block';
    minBtn.textContent = minimized ? '+' : '\u2013';
  };

  document.body.appendChild(hud);
}
"""


async def inject_review_overlay(
    page: Page,
    *,
    subtitle: str,
    filled_count: int,
    resume_uploaded: bool,
    has_captcha: bool,
    needs_review: list[dict[str, Any]],
    scope: Page | Frame | None = None,
) -> None:
    """Inject the floating Review & Submit HUD into the top-level page.

    When form fields live inside an embedded cross-origin iframe (such as
    `?gh_jid=...` Greenhouse pages), also injects the amber highlight CSS
    into `scope` and exposes a Python bridge so HUD jump buttons can scroll
    and pulse elements inside the iframe.
    """
    is_child_frame = (
        scope is not None
        and scope is not page
        and scope != getattr(page, "main_frame", None)
    )
    if is_child_frame:
        try:
            await scope.evaluate(_REVIEW_STYLE_JS)
        except Exception:
            pass

        async def _scroll_in_frames(review_id: str) -> bool:
            if not isinstance(review_id, str) or not _REVIEW_ID_RE.match(review_id):
                return False
            frames: list[Any] = []
            if scope is not None:
                frames.append(scope)
            try:
                for f in page.frames:
                    if f not in frames:
                        frames.append(f)
            except Exception:
                pass
            for frame in frames:
                try:
                    if getattr(frame, "is_detached", lambda: False)():
                        continue
                    has_target = await frame.locator(f'[data-jw-review-id="{review_id}"]').count() > 0
                    if not has_target:
                        continue
                    if frame != getattr(page, "main_frame", None):
                        try:
                            frame_el = await frame.frame_element()
                            await frame_el.scroll_into_view_if_needed(timeout=2000)
                        except Exception:
                            pass
                    if await frame.evaluate(_SCROLL_TO_REVIEW_JS, review_id):
                        return True
                except Exception:
                    continue
            return False

        try:
            await page.expose_function("__jwScrollToReviewField", _scroll_in_frames)
        except Exception:
            # Already exposed on this page or blocked; HUD still works without bridge
            pass

    try:
        await page.evaluate(
            _OVERLAY_JS,
            {
                "subtitle": subtitle,
                "filledCount": filled_count,
                "resumeUploaded": resume_uploaded,
                "hasCaptcha": has_captcha,
                "needsReview": needs_review,
            },
        )
    except Exception:
        # Never fail a fill just because CSP/frame restrictions blocked the overlay
        pass
