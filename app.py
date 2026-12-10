from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from io import BytesIO
import zipfile

import pandas as pd
import streamlit as st
from dotenv import load_dotenv
from google import genai

# Always prefer the project's .env over stale Windows environment variables.
APP_DIR = Path(__file__).resolve().parent
load_dotenv(APP_DIR / ".env", override=True)
DB_PATH = APP_DIR / "reddit_agent_data.sqlite3"

st.set_page_config(page_title="Reddit Engagement Assistant", page_icon="🧭", layout="wide")

SEED_SUBREDDITS = [
    ("r/Daytrading", "Trading", "Discussions about day-trading setups, risk controls, market conditions, and lessons learned."),
    ("r/options", "Trading", "Options strategies, volatility, Greeks, and trade management."),
    ("r/wallstreetbets", "Trading", "High-volume retail-investor discussions; participate only when a genuinely useful contribution fits."),
    ("r/fundedoptions", "Trading", "Assignment reference community; verify current activity and fit before prioritizing."),
    ("r/StockMarket", "Trading / Fintech", "Broad market discussion, investing questions, and market news."),
    ("r/algotrading", "Trading / Fintech", "Algorithmic trading, backtesting, data, execution, and quantitative strategies."),
    ("r/fintech", "Fintech", "Financial technology, payments, infrastructure, regulation, and industry trends."),
    ("r/CryptoTradingBot", "Crypto", "Trading bots, automation, and crypto strategy design."),
    ("r/CryptoCurrency", "Crypto", "Broad cryptocurrency discussion; avoid promotional, speculative, or repetitive comments."),
    ("r/Polymarket", "Crypto / Prediction markets", "Prediction markets and event-contract discussion."),
    ("r/injective", "Crypto", "Injective ecosystem, blockchain technology, and related projects."),
    ("r/LocalLLaMA", "AI / GPU hardware", "Local language models, inference, model setup, and hardware requirements."),
    ("r/comfyui", "AI / GPU hardware", "ComfyUI workflows, image generation, nodes, and GPU performance."),
    ("r/StableDiffusion", "AI / GPU hardware", "AI image-generation workflows, model setup, performance, and troubleshooting."),
    ("r/nvidia", "AI / GPU hardware", "GPU hardware, drivers, performance, and NVIDIA-related technical discussions."),
]


def connect_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def migrate_activity_schema(con: sqlite3.Connection) -> None:
    """Allow draft/approval rows without a Reddit comment permalink."""
    info = {row["name"]: row for row in con.execute("PRAGMA table_info(activity)")}
    if not info:
        return

    # Older builds declared comment_url NOT NULL UNIQUE, which prevented an
    # activity row for an unposted draft. Rebuild once with a nullable URL.
    if info.get("comment_url") and int(info["comment_url"]["notnull"]):
        con.execute("""
            CREATE TABLE activity_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                draft_id INTEGER,
                created_at TEXT NOT NULL,
                posted_at TEXT NOT NULL DEFAULT '',
                subreddit TEXT NOT NULL,
                niche TEXT NOT NULL DEFAULT '',
                rationale TEXT NOT NULL DEFAULT '',
                post_url TEXT NOT NULL,
                post_title TEXT NOT NULL,
                post_age_hours REAL NOT NULL,
                comment_text TEXT NOT NULL,
                comment_url TEXT,
                status TEXT NOT NULL DEFAULT 'Draft generated',
                notes TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(draft_id) REFERENCES drafts(id)
            )
        """)
        con.execute("""
            INSERT INTO activity_new(
                id,draft_id,created_at,posted_at,subreddit,niche,rationale,
                post_url,post_title,post_age_hours,comment_text,comment_url,status,notes
            )
            SELECT id,draft_id,created_at,posted_at,subreddit,niche,rationale,
                   post_url,post_title,post_age_hours,comment_text,comment_url,status,notes
            FROM activity
        """)
        con.execute("DROP TABLE activity")
        con.execute("ALTER TABLE activity_new RENAME TO activity")

    # Multiple draft-stage entries may have a NULL comment URL. Real Reddit
    # comment permalinks and draft_id values remain unique.
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_activity_comment_url "
                "ON activity(comment_url) WHERE comment_url IS NOT NULL AND TRIM(comment_url) <> ''")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_activity_draft_id "
                "ON activity(draft_id) WHERE draft_id IS NOT NULL")


def sync_draft_to_activity(
    con: sqlite3.Connection,
    draft_id: int,
    status: str | None = None,
    comment_text: str | None = None,
    comment_url: str | None = None,
    posted_at: str | None = None,
    notes: str | None = None,
) -> None:
    """Keep one persistent activity row per draft through its full lifecycle."""
    draft = con.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
    if draft is None:
        raise ValueError(f"Draft #{draft_id} does not exist.")

    community = con.execute(
        "SELECT niche,rationale FROM communities WHERE subreddit=?", (draft["subreddit"],)
    ).fetchone()
    niche = community["niche"] if community else ""
    rationale = community["rationale"] if community else ""
    effective_status = status or draft["status"]
    effective_comment = comment_text
    if effective_comment is None:
        effective_comment = draft["approved_text"] or extract_suggested_comment(draft["draft_text"])
    effective_url = comment_url if comment_url is not None else (draft["comment_url"] or None)
    effective_posted_at = posted_at if posted_at is not None else (draft["posted_at"] or "")
    if notes is not None:
        effective_notes = notes
    elif draft["notes"]:
        effective_notes = draft["notes"]
    else:
        effective_notes = {
            "Draft generated": "Draft saved for review. Not posted.",
            "Approved - ready to post": "Approved by user; awaiting manual posting. Not yet marked as posted.",
            "Posted - manually confirmed": "Manually confirmed as posted by the user.",
        }.get(effective_status, "")

    existing = con.execute("SELECT id FROM activity WHERE draft_id=?", (draft_id,)).fetchone()
    values = (
        effective_posted_at,
        draft["subreddit"],
        niche,
        rationale,
        draft["post_url"],
        draft["post_title"],
        draft["post_age_hours"],
        effective_comment,
        effective_url,
        effective_status,
        effective_notes,
        draft_id,
    )
    if existing:
        con.execute(
            """UPDATE activity SET posted_at=?,subreddit=?,niche=?,rationale=?,post_url=?,
               post_title=?,post_age_hours=?,comment_text=?,comment_url=?,status=?,notes=?
               WHERE draft_id=?""",
            values,
        )
    else:
        con.execute(
            """INSERT INTO activity(
               draft_id,created_at,posted_at,subreddit,niche,rationale,post_url,post_title,
               post_age_hours,comment_text,comment_url,status,notes
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                draft_id, draft["created_at"], effective_posted_at, draft["subreddit"],
                niche, rationale, draft["post_url"], draft["post_title"],
                draft["post_age_hours"], effective_comment, effective_url,
                effective_status, effective_notes,
            ),
        )


def init_db() -> None:
    with connect_db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS communities (
            subreddit TEXT PRIMARY KEY,
            niche TEXT NOT NULL DEFAULT '',
            rationale TEXT NOT NULL DEFAULT '',
            selected INTEGER NOT NULL DEFAULT 1,
            rules_text TEXT NOT NULL DEFAULT '',
            rules_url TEXT NOT NULL DEFAULT '',
            wiki_url TEXT NOT NULL DEFAULT '',
            ai_policy TEXT NOT NULL DEFAULT 'Not checked',
            promo_policy TEXT NOT NULL DEFAULT 'Not checked',
            links_policy TEXT NOT NULL DEFAULT 'Not checked',
            other_notes TEXT NOT NULL DEFAULT '',
            rules_checked_at TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            subreddit TEXT NOT NULL,
            post_url TEXT NOT NULL DEFAULT '',
            post_title TEXT NOT NULL,
            post_body TEXT NOT NULL,
            post_age_hours REAL NOT NULL,
            rules_snapshot TEXT NOT NULL DEFAULT '',
            draft_text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'Draft generated',
            approved_text TEXT NOT NULL DEFAULT '',
            comment_url TEXT NOT NULL DEFAULT '',
            posted_at TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS activity (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            draft_id INTEGER,
            created_at TEXT NOT NULL,
            posted_at TEXT NOT NULL DEFAULT '',
            subreddit TEXT NOT NULL,
            niche TEXT NOT NULL DEFAULT '',
            rationale TEXT NOT NULL DEFAULT '',
            post_url TEXT NOT NULL,
            post_title TEXT NOT NULL,
            post_age_hours REAL NOT NULL,
            comment_text TEXT NOT NULL,
            comment_url TEXT,
            status TEXT NOT NULL DEFAULT 'Draft generated',
            notes TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(draft_id) REFERENCES drafts(id)
        );
        """)
        migrate_activity_schema(con)

        count = con.execute("SELECT COUNT(*) FROM communities").fetchone()[0]
        if count == 0:
            con.executemany(
                "INSERT INTO communities(subreddit,niche,rationale,selected) VALUES(?,?,?,1)",
                SEED_SUBREDDITS,
            )

        # Import the two already-posted comments from the user's previous tracker.
        # INSERT OR IGNORE makes this migration safe to run on every app launch.
        legacy_rows = [
            (
                "2026-12-09 19:29 (imported)",
                "2026-12-09 19:29 (posting time not supplied)",
                "r/Daytrading",
                "Trading",
                "People discuss day-trading setups, risk controls, market conditions, and lessons learned.",
                "https://www.reddit.com/r/Daytrading/comments/1ygwiwg/strategy_exposure_and_statistical_value/",
                "Post title not included in source CSV",
                1.0,
                "Comment text not included in source CSV",
                "https://www.reddit.com/r/Daytrading/comments/1ygwiwg/comment/19tvjv74w377k/?context=3",
                "Posted - imported from previous tracker",
                "Imported from 2026-12-09T19-29_export.csv. Source marks Posted by me=True. Exact post title, comment text, and posting timestamp were not supplied."
            ),
            (
                "2026-12-09 19:29 (imported)",
                "2026-12-09 19:29 (posting time not supplied)",
                "r/Daytrading",
                "Trading",
                "People discuss day-trading setups, risk controls, market conditions, and lessons learned.",
                "https://www.reddit.com/r/Daytrading/comments/1ygxv4m/spy_traders_whats_the_best_opening_range_to_trade/",
                "Post title not included in source CSV",
                0.0,
                "Comment text not included in source CSV",
                "https://www.reddit.com/r/Daytrading/comments/1ygxv4m/comment/19tvkmgu5zgrk/?context=3",
                "Posted - imported from previous tracker",
                "Imported from 2026-12-09T19-29_export.csv. Source marks Posted by me=True. Exact post title, comment text, and posting timestamp were not supplied."
            ),
        ]
        con.executemany(
            """INSERT OR IGNORE INTO activity(
                created_at,posted_at,subreddit,niche,rationale,post_url,post_title,
                post_age_hours,comment_text,comment_url,status,notes
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            legacy_rows,
        )

        # Backfill the complete lifecycle log for drafts created by older builds.
        # In particular, this keeps the existing NVIDIA approval visible as
        # "Approved - ready to post" without pretending it was published.
        for draft_row in con.execute("SELECT id FROM drafts ORDER BY id").fetchall():
            sync_draft_to_activity(con, int(draft_row["id"]))


def now_local() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def get_communities() -> pd.DataFrame:
    with connect_db() as con:
        return pd.read_sql_query("SELECT * FROM communities ORDER BY subreddit", con)


def get_drafts() -> pd.DataFrame:
    with connect_db() as con:
        return pd.read_sql_query("SELECT id,created_at,subreddit,post_title,post_url,post_age_hours,status,comment_url FROM drafts ORDER BY id DESC", con)


def get_activity() -> pd.DataFrame:
    with connect_db() as con:
        return pd.read_sql_query("SELECT * FROM activity ORDER BY id DESC", con)


def get_community(subreddit: str) -> dict[str, Any]:
    with connect_db() as con:
        row = con.execute("SELECT * FROM communities WHERE subreddit=?", (subreddit,)).fetchone()
        return dict(row) if row else {}


def save_community(data: dict[str, Any]) -> None:
    fields = ["niche", "rationale", "selected", "rules_text", "rules_url", "wiki_url", "ai_policy", "promo_policy", "links_policy", "other_notes", "rules_checked_at"]
    values = [data.get(k, "") for k in fields]
    with connect_db() as con:
        con.execute(
            "INSERT INTO communities(subreddit," + ",".join(fields) + ") VALUES(?" + ",?" * len(fields) + ") "
            "ON CONFLICT(subreddit) DO UPDATE SET " + ",".join(f"{f}=excluded.{f}" for f in fields),
            [data["subreddit"], *values],
        )



def config_value(name: str, default: str = "") -> str:
    try:
        value = st.secrets.get(name)
    except Exception:
        value = None

    if value is None or not str(value).strip():
        value = os.getenv(name, default)

    return str(value or default).strip()


def gemini_text(prompt: str) -> str:
    key = config_value("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY is missing. Configure Streamlit Secrets.")

    model = config_value("GEMINI_MODEL", "gemini-3.5-flash-lite")
    client = genai.Client(api_key=key)
    response = client.models.generate_content(model=model, contents=prompt)
    result = (response.text or "").strip()
    if not result:
        raise RuntimeError("Gemini returned an empty response.")
    return result



def normalize_reddit_url(url: str) -> bool:
    return bool(re.match(r"^https?://(www\.)?reddit\.com/", (url or "").strip(), re.I))


def extract_suggested_comment(text: str) -> str:
    match = re.search(r"SUGGESTED COMMENT:\s*(.*?)(?:\n\s*WHY IT FITS:|\n\s*BEFORE POSTING:|$)", text, re.I | re.S)
    return match.group(1).strip() if match else text.strip()


init_db()

st.title("🧭 Reddit Engagement Assistant")
st.caption("Persistent, human-approved workflow: research notes → draft → your approval → manual posting → one-field confirmation.")

with st.sidebar:
    st.header("Setup status")
    st.write("Gemini drafting: " + ("✅ API key loaded" if config_value("GEMINI_API_KEY") else "⚪ API key missing"))
    st.write("Storage: Local SQLite database")
    st.write("Reddit connection: Not connected / API approval pending")
    st.write("Publishing: Manual only — approval required")
    st.caption(f"Database: {DB_PATH.name}")
    st.divider()
    st.warning("No Reddit scraping, auto-posting, voting, DMs, or karma automation. Do not use Reddit data APIs until Reddit has approved your access.")

research_tab, draft_tab, approval_tab, tracker_tab, guide_tab = st.tabs([
    "1. Communities & rules", "2. Find & draft", "3. Approve & publish", "4. Activity & export", "5. Setup & limits"
])

with research_tab:
    st.subheader("Community shortlist and rules notebook")
    st.info("The starter list explains why each community may fit. Current rules are NOT pre-verified. Until Reddit approves your API access, add the rules text and official rules/wiki URLs you personally open. The app stores these notes and asks Gemini to assess them; it does not scrape Reddit.")
    communities = get_communities()
    display_cols = ["subreddit", "niche", "rationale", "selected", "ai_policy", "promo_policy", "rules_checked_at"]
    edited = st.data_editor(
        communities[display_cols],
        hide_index=True,
        use_container_width=True,
        num_rows="dynamic",
        key="community_editor_v2",
        column_config={
            "subreddit": st.column_config.TextColumn("Subreddit", required=True),
            "niche": st.column_config.TextColumn("Niche"),
            "rationale": st.column_config.TextColumn("Why selected", width="large"),
            "selected": st.column_config.CheckboxColumn("Include"),
            "ai_policy": st.column_config.SelectboxColumn("AI policy", options=["Not checked", "Allowed", "Disclosure required", "Prohibited", "Unclear"]),
            "promo_policy": st.column_config.SelectboxColumn("Promotion policy", options=["Not checked", "Allowed with limits", "Prohibited", "Unclear"]),
            "rules_checked_at": st.column_config.TextColumn("Rules checked at"),
        },
    )
    if st.button("Save community shortlist", type="primary"):
        for _, row in edited.iterrows():
            name = str(row.get("subreddit", "")).strip()
            if not name:
                continue
            old = get_community(name)
            def clean_cell(value: Any, fallback: str = "") -> str:
                return fallback if pd.isna(value) else str(value).strip()
            old.update({"subreddit": name, "niche": clean_cell(row.get("niche", "")), "rationale": clean_cell(row.get("rationale", "")), "selected": int(bool(row.get("selected", False))) if not pd.isna(row.get("selected", False)) else 0, "ai_policy": clean_cell(row.get("ai_policy", "Not checked"), "Not checked"), "promo_policy": clean_cell(row.get("promo_policy", "Not checked"), "Not checked"), "rules_checked_at": clean_cell(row.get("rules_checked_at", ""))})
            save_community(old)
        st.success("Community shortlist saved to the local database.")
        st.rerun()

    st.divider()
    st.subheader("Save or update rules for a community")
    names = get_communities()["subreddit"].tolist()
    selected_sub = st.selectbox("Choose subreddit", names, key="rules_sub_select")
    current = get_community(selected_sub)
    with st.form("rules_form_v2"):
        rules_text = st.text_area("Paste the current subreddit rules / relevant wiki guidance", value=current.get("rules_text", ""), height=180)
        c1, c2 = st.columns(2)
        with c1:
            rules_url = st.text_input("Official subreddit rules URL", value=current.get("rules_url", ""), placeholder="https://www.reddit.com/r/.../about/rules")
            ai_policy = st.selectbox("AI-assisted writing policy", ["Not checked", "Allowed", "Disclosure required", "Prohibited", "Unclear"], index=["Not checked", "Allowed", "Disclosure required", "Prohibited", "Unclear"].index(current.get("ai_policy", "Not checked")))
        with c2:
            wiki_url = st.text_input("Wiki / FAQ URL (optional)", value=current.get("wiki_url", ""))
            promo_policy = st.selectbox("Promotion / self-promotion policy", ["Not checked", "Allowed with limits", "Prohibited", "Unclear"], index=["Not checked", "Allowed with limits", "Prohibited", "Unclear"].index(current.get("promo_policy", "Not checked")))
        other_notes = st.text_area("Other restrictions / moderator guidance", value=current.get("other_notes", ""), height=90)
        save_rules = st.form_submit_button("Save rules notebook")
    if save_rules:
        current.update({"subreddit": selected_sub, "rules_text": rules_text, "rules_url": rules_url, "wiki_url": wiki_url, "ai_policy": ai_policy, "promo_policy": promo_policy, "other_notes": other_notes, "rules_checked_at": now_local()})
        save_community(current)
        st.success("Rules saved. This community's notes will be attached to future drafts.")
        st.rerun()

    if st.button("Ask Gemini to audit saved rules", key="audit_rules"):
        info = get_community(selected_sub)
        if not info.get("rules_text", "").strip():
            st.warning("Paste the community rules first. Gemini cannot audit rules it has not been given.")
        else:
            with st.spinner("Reviewing the rules you supplied..."):
                try:
                    audit = gemini_text(f"Review these user-supplied subreddit rules for a human commenter. Do not claim these are complete or current beyond the supplied text. Identify rules relevant to comments, AI-generated/AI-assisted text, self-promotion, links, spam/repetition, disclosure, account restrictions, and financial/crypto claims. Return a concise checklist, quote short rule phrases only, identify missing/ambiguous items, and end with a verdict: SAFE TO DRAFT / NEEDS HUMAN CHECK / DO NOT DRAFT.\nSubreddit: {selected_sub}\nRules URL: {info.get('rules_url','')}\nWiki URL: {info.get('wiki_url','')}\nRules text:\n{info['rules_text']}\nOther notes:\n{info.get('other_notes','')}")
                    st.session_state["latest_rules_audit"] = audit
                except Exception as exc:
                    st.error(f"Rules audit failed: {type(exc).__name__}: {exc}")
    if st.session_state.get("latest_rules_audit"):
        st.markdown("**Latest rules audit**")
        st.markdown(st.session_state["latest_rules_audit"])
    st.caption("Rules may change. Re-open the official rules page before each new participation session; an AI audit is a helper, not a moderation guarantee.")

with draft_tab:
    st.subheader("Prepare a comment for your review")
    st.warning("Until Reddit approves your API access, you must open Reddit yourself and provide the post details. The app does not scrape or fetch posts.")
    communities = get_communities()
    available = communities[communities["selected"] == 1]["subreddit"].tolist()
    if not available:
        available = communities["subreddit"].tolist()
    with st.form("draft_form_v2"):
        subreddit = st.selectbox("Subreddit", available or ["r/Daytrading"])
        c1, c2 = st.columns(2)
        with c1:
            post_url = st.text_input("Original Reddit post URL", placeholder="https://www.reddit.com/r/.../comments/...")
            post_age = st.number_input("Post age (hours)", min_value=0.0, max_value=8760.0, value=6.0, step=0.5)
            title = st.text_input("Post title")
        with c2:
            user_input = st.text_area("What can you genuinely add?", height=110, placeholder="Your own knowledge or a useful point. Do not invent experience.")
            context = st.text_area("Relevant thread context / existing comments", height=110)
        body = st.text_area("Post body / question", height=150)
        confirmed_rules = st.checkbox("I opened and checked this subreddit's current rules for this participation.")
        confirmed_ai = st.checkbox("I confirmed that AI-assisted drafting is allowed, or I will make any required disclosure.")
        generate = st.form_submit_button("Generate draft", type="primary")
    if generate:
        community = get_community(subreddit)
        if not title.strip() or not body.strip():
            st.error("Add the post title and enough body text to understand the discussion.")
        elif post_url.strip() and not normalize_reddit_url(post_url):
            st.error("The post URL must be a Reddit URL.")
        elif post_age > 48:
            st.error("This post is older than the 48-hour assignment limit.")
        elif not confirmed_rules or not confirmed_ai:
            st.error("Confirm that you personally checked the current rules and AI-writing policy before drafting.")
        elif community.get("ai_policy") == "Prohibited":
            st.error("Draft blocked: this community is marked as prohibiting AI-assisted writing. Participate without this AI draft, if otherwise allowed.")
        else:
            rule_bundle = "\n".join([
                f"AI policy: {community.get('ai_policy','Not checked')}",
                f"Promotion policy: {community.get('promo_policy','Not checked')}",
                f"Rules URL: {community.get('rules_url','')}",
                f"Wiki URL: {community.get('wiki_url','')}",
                f"Rules text: {community.get('rules_text','')}",
                f"Other notes: {community.get('other_notes','')}",
            ])
            prompt = f"""You are a cautious Reddit comment-writing assistant. Prepare one draft for human review only. Never post, vote, manipulate karma, spam, or invent first-hand experience.
Subreddit: {subreddit}
Post age: {post_age} hours (maximum 48)
Post title: {title}
Post body: {body}
Existing thread context: {context}
Human's genuine contribution: {user_input or 'None supplied; do not invent personal experience.'}
Saved community rules and policy notes (user-supplied; do not assume complete):
{rule_bundle}

Write one concise, specific, natural comment (usually 40-100 words). No generic praise, sales pitch, hashtags, unnecessary links, or request for upvotes. Do not give personalized financial advice or promise returns. Respect AI disclosure requirements. If the post/rules/context make commenting inappropriate, say DO NOT COMMENT and explain. Return exactly these headings:
SUGGESTED COMMENT:
WHY IT FITS:
RULE CHECK:
BEFORE POSTING:
"""
            with st.spinner("Gemini is preparing a draft..."):
                try:
                    draft_text = gemini_text(prompt)
                    with connect_db() as con:
                        cur = con.execute("INSERT INTO drafts(created_at,subreddit,post_url,post_title,post_body,post_age_hours,rules_snapshot,draft_text,status) VALUES(?,?,?,?,?,?,?,?,?)", (now_local(), subreddit, post_url.strip(), title.strip(), body.strip(), float(post_age), rule_bundle, draft_text, "Draft generated"))
                        draft_id = cur.lastrowid
                        sync_draft_to_activity(
                            con, int(draft_id), status="Draft generated",
                            comment_text=extract_suggested_comment(draft_text),
                            notes="Not posted. Draft saved for review."
                        )
                    st.session_state["active_draft_id"] = int(draft_id)
                    st.success(f"Draft saved as #{draft_id}. Review it in the Approve & publish tab.")
                    st.markdown(draft_text)
                except Exception as exc:
                    st.error(f"Draft generation failed: {type(exc).__name__}: {exc}")

with approval_tab:
    st.subheader("Review and approve each comment")
    with connect_db() as con:
        pending_rows = con.execute("SELECT * FROM drafts WHERE status IN ('Draft generated','Approved - ready to post') ORDER BY id DESC").fetchall()
    if not pending_rows:
        st.info("No drafts waiting for review. Generate one in the previous tab.")
    else:
        labels = [f"#{r['id']} · {r['subreddit']} · {r['post_title'][:75]} · {r['status']}" for r in pending_rows]
        selected_label = st.selectbox("Choose a draft", labels)
        chosen = pending_rows[labels.index(selected_label)]
        st.write(f"**Post:** {chosen['post_title']}")
        st.write(f"**Subreddit:** {chosen['subreddit']} · **Age at drafting:** {chosen['post_age_hours']} hours")
        if chosen["post_url"]:
            st.markdown(f"[Open original Reddit post]({chosen['post_url']})")
        with st.form(f"approve_form_{chosen['id']}"):
            edited_comment = st.text_area("Review and edit the exact comment you intend to post", value=extract_suggested_comment(chosen["draft_text"]), height=180)
            approval = st.checkbox("I have checked the facts, subreddit rules, disclosure requirements, and rewritten this in my own voice where needed.")
            approve_btn = st.form_submit_button("Approve this comment for manual posting", type="primary")
        if approve_btn:
            if not edited_comment.strip():
                st.error("The approved comment cannot be empty.")
            elif not approval:
                st.error("Please confirm your review before approving.")
            else:
                with connect_db() as con:
                    con.execute("UPDATE drafts SET approved_text=?, status='Approved - ready to post' WHERE id=?", (edited_comment.strip(), chosen["id"]))
                    sync_draft_to_activity(
                        con, int(chosen["id"]), status="Approved - ready to post",
                        comment_text=edited_comment.strip(),
                        notes="Approved by user; awaiting manual posting. Not yet marked as posted."
                    )
                st.success("Approved and saved. The item is now visible in the Persistent Activity Log as awaiting manual posting.")
                st.rerun()
        if chosen["status"] == "Approved - ready to post":
            st.markdown("**Approved comment — copy and post manually:**")
            st.code(chosen["approved_text"], language=None)
            st.button("Copy-ready text is shown above", disabled=True)
            with st.form(f"posted_form_{chosen['id']}"):
                comment_url = st.text_input("After publishing, paste the permalink to your comment", placeholder="https://www.reddit.com/r/.../comments/.../comment_id/")
                notes = st.text_input("Optional note (e.g. reply received; follow-up needed)")
                confirm_posted = st.form_submit_button("Confirm I posted this comment and save activity")
            if confirm_posted:
                if not normalize_reddit_url(comment_url):
                    st.error("Paste the actual Reddit comment permalink. The activity will not be marked posted without it.")
                else:
                    posted_timestamp = now_local()
                    try:
                        with connect_db() as con:
                            # Update the existing draft/activity row instead of creating a
                            # second record. The transaction commits when this block exits.
                            existing_url = con.execute(
                                "SELECT draft_id FROM activity WHERE comment_url=? AND comment_url IS NOT NULL",
                                (comment_url.strip(),),
                            ).fetchone()
                            if existing_url and existing_url["draft_id"] != chosen["id"]:
                                raise sqlite3.IntegrityError("This comment permalink is already assigned to another activity record.")

                            con.execute(
                                "UPDATE drafts SET status='Posted - manually confirmed', comment_url=?, posted_at=?, notes=? WHERE id=?",
                                (comment_url.strip(), posted_timestamp, notes.strip(), chosen["id"]),
                            )
                            sync_draft_to_activity(
                                con, int(chosen["id"]),
                                status="Posted - manually confirmed",
                                comment_text=chosen["approved_text"],
                                comment_url=comment_url.strip(),
                                posted_at=posted_timestamp,
                                notes=notes.strip() or "Manually confirmed as posted by the user.",
                            )
                    except sqlite3.IntegrityError:
                        st.error("That comment URL is already recorded. Check the Activity & export tab or use the correct comment permalink.")
                    except Exception as exc:
                        st.error(f"Could not save the activity record: {type(exc).__name__}: {exc}")
                    else:
                        # Do not call st.rerun() inside the SQLite context manager:
                        # Streamlit interrupts execution and the transaction rolls back.
                        st.success("Posted confirmation saved. The existing activity row has been updated and the draft status is now Posted.")
                        st.rerun()


with tracker_tab:
    st.subheader("Persistent activity log — drafts, approvals & posted comments")
    activity = get_activity()
    drafts = get_drafts()
    m1, m2, m3 = st.columns(3)
    posted_mask = activity["status"].astype(str).str.startswith("Posted") if not activity.empty else pd.Series(dtype=bool)
    m1.metric("Confirmed posted comments", int(posted_mask.sum()))
    m2.metric("Activity records", len(activity))
    m3.metric("Awaiting approval / posting", int(drafts["status"].isin(["Draft generated", "Approved - ready to post"]).sum()) if not drafts.empty else 0)
    if activity.empty:
        st.info("No activity records yet. Newly generated drafts will appear here, then change status when approved and manually posted.")
    else:
        st.caption("Drafts and approved-but-not-posted comments are included. A record is counted as posted only after you confirm it with its actual Reddit comment permalink.")
        st.dataframe(activity, use_container_width=True, hide_index=True)
        st.download_button("Download complete activity CSV", activity.to_csv(index=False).encode("utf-8-sig"), "reddit_activity_log.csv", "text/csv")
    st.divider()
    st.subheader("Draft history")
    if drafts.empty:
        st.caption("No drafts saved yet.")
    else:
        st.dataframe(drafts, use_container_width=True, hide_index=True)
        st.download_button("Download complete draft history CSV", drafts.to_csv(index=False).encode("utf-8-sig"), "reddit_draft_history.csv", "text/csv")
    st.divider()
    st.subheader("Google Sheets export")
    communities = get_communities()
    export_zip = BytesIO()
    with zipfile.ZipFile(export_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Community Research.csv", communities.to_csv(index=False).encode("utf-8-sig"))
        zf.writestr("Activity Log.csv", activity.to_csv(index=False).encode("utf-8-sig"))
        zf.writestr("Draft History.csv", drafts.to_csv(index=False).encode("utf-8-sig"))
    st.download_button("Download all report tabs (.zip)", export_zip.getvalue(), "reddit_agent_reports.zip", "application/zip", type="primary")
    st.caption("Import each CSV into a separate tab in Google Sheets. Two previously posted r/Daytrading comments from your supplied tracker have been preloaded. Their URLs, subreddit, and post ages are preserved; the source CSV did not contain the post titles, comment text, or posting timestamps. Records are stored locally in SQLite and persist across Streamlit restarts; back up reddit_agent_data.sqlite3.")

with guide_tab:
    st.subheader("What this version does")
    st.markdown("""
- Keeps the subreddit shortlist, selection rationale, rules notes, source URLs, and policy labels in a local SQLite database.
- Lets you paste current rules and have Gemini audit the supplied text for AI-use, promotion, links, spam, disclosure, and other restrictions.
- Requires you to confirm that you checked the current rules before generating a draft.
- Saves every generated draft automatically in both Draft History and the Persistent Activity Log.
- Requires a separate human approval for every comment; you can edit the exact text before approving. The activity row changes to “Approved - ready to post”.
- Never publishes automatically. After you post manually, you paste only the comment permalink; the existing activity row is updated to “Posted - manually confirmed” rather than being duplicated.
- Preloads your two previously posted r/Daytrading comments from the supplied tracker, preserving both post URLs and comment permalinks; unavailable title/comment/timestamp fields are clearly marked as missing.\n- Keeps an unlimited append-only activity history and exports CSVs for Google Sheets.

**Not available yet:** automatic subreddit-rule fetching, post discovery, reading live threads, automatic comment-link detection, or Google Sheets live sync. Reddit's current policy requires explicit approval before programmatic access to Reddit data; this build does not scrape or bypass that requirement. Once you receive written/API approval and the permitted scope is clear, the Reddit integration can be added using the approved OAuth method.

**Important:** Rules change and a rules audit cannot guarantee moderator acceptance. Always verify the official rules page, avoid spam/repetitive comments, do not seek votes, and do not treat karma as guaranteed.
""")
    st.markdown("**Reddit policy references:** [Responsible Builder Policy](https://support.reddithelp.com/hc/en-us/articles/16693988535309-Moderation-Bots-Tooling) · [Don't break the site](https://support.reddithelp.com/hc/en-us/articles/360043512931-Don-t-break-the-site) · [Data API Terms](https://redditinc.com/policies/data-api-terms)")

st.caption("Local-first human-in-the-loop tool. Your Gemini prompt includes the post text and rules you provide; review Google's applicable API/data terms before sending sensitive information.")
