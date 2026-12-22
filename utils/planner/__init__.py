"""AI Workout Planner (Anthropic Claude API). See README "AI Workout Planner".

config    - API key (environment / Streamlit secrets only), settings, access
usage     - request log: daily limits, duplicate-request guard, usage reports
schema    - questionnaire and structured response (Pydantic)
context   - the signed-in user's own training data sent with a request
prompts   - system prompt and user message
validate  - checks a plan against the user's catalog and limits
client    - the single Messages API request and error handling
workout   - opens a chosen plan in the existing workout editor (in memory)
"""
