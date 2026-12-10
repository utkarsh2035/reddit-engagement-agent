REDDIT ENGAGEMENT ASSISTANT - ACTIVITY LOG FIXED BUILD

WHAT WAS FIXED
- The activity-save action previously called Streamlit rerun before the SQLite
  transaction committed. Streamlit interrupted the run and SQLite rolled back
  the activity insert/update. The rerun now happens only after the transaction
  has exited and committed.
- The Activity Log now tracks each draft from creation through approval and
  manual posting, with one row per draft:
    Draft generated -> Approved - ready to post -> Posted - manually confirmed
- Confirming a post updates the existing activity row instead of inserting a
  second row. Duplicate comment permalinks are still rejected.
- The database migration preserves the two previously imported r/Daytrading
  activities and makes comment_url nullable so drafts can appear before a
  comment permalink exists.
- Your existing NVIDIA draft is already included in Activity Log as
  "Approved - ready to post". It has no posted timestamp or comment permalink
  because the supplied database showed it was approved but not yet confirmed
  as posted. It remains in Draft History too.

WINDOWS SETUP
1. Extract this ZIP into a new folder.
2. Copy your existing .env file from your previous project folder into this
   folder. Do not share your .env or Gemini API key.
   Alternatively, copy .env.example to .env and add your own Gemini API key.
3. Double-click run_windows.bat. It creates a virtual environment if needed,
   installs requirements, and launches Streamlit.
4. To launch manually:
     .venv\Scripts\activate
     python -m pip install -r requirements.txt
     python -m streamlit run app.py

DATA
- The included reddit_agent_data.sqlite3 is your uploaded project database,
  migrated to the new schema and saved with the NVIDIA approved draft in the
  Activity Log.
- Back up reddit_agent_data.sqlite3 before replacing it with any other copy.
- Keep this database in the same folder as app.py. SQLite stores all drafts,
  approvals, activity history, community selection, and saved rules locally.

POSTING WORKFLOW
1. Create a draft in Find & draft.
2. Review and approve it in Approve & publish.
3. The Activity Log immediately shows it as Approved - ready to post.
4. Publish the comment manually on Reddit.
5. Paste the actual Reddit comment permalink and confirm. The same row changes
   to Posted - manually confirmed.

SAFETY / LIMITATIONS
- The app does not auto-post, vote, send DMs, or automate karma.
- Keep manual approval before each comment. Verify current subreddit rules and
  AI-assisted writing policies yourself before participating.
- Do not connect to Reddit programmatically unless you have the required
  permission and API approval for your intended use.
