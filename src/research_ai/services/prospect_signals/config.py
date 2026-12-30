"""What a prospect signals run searches for, and how far it may go.

These are code, not settings: a change ships with a deploy. The watchlist
itself is in the database (``ProspectWatchlistAccount``).
"""

# --- X ------------------------------------------------------------------------

# X bills $0.005 per post returned, so 2,000 posts is at most about $10 a run.
# The watchlist alone posts about 1,100 times a week.
MAX_POSTS_PER_RUN = 2000
LANG = "en"

# "replies": fetch every post and quote post from watchlist accounts, and
# their replies only when they have a keyword. "all": require a keyword
# everywhere, which is far cheaper and misses short remarks over a quoted post.
KEYWORDS_APPLY_TO = "replies"
KEYWORDS = (
    "research",
    "study",
    "studies",
    "trial",
    "experiment",
    "replicate",
    "fund",
    "funding",
    "science",
    "scientists",
)

# Exact phrases searched across all of X. Keep them specific: a bare "I'd
# fund" or "happy to fund" matched only small talk in a live test.
INTENT_PHRASES = (
    "someone should fund",
    "someone should study",
    "someone should research",
    "someone should run a trial",
    "why is nobody studying",
    "why is no one studying",
    "why has nobody studied",
    "why hasn't anyone studied",
    "why isn't anyone researching",
    "I wish someone would study",
    "would fund a study",
    "I'd fund a study",
    "would fund a trial",
    "I'd fund a trial",
    "happy to fund a study",
    "would pay for a study",
    "we need a study",
    "there should be a study",
    "we need more research on",
    "want to fund research",
    "looking to fund research",
)
# An intent post must also contain one of these words. "study" is left out on
# purpose, so that "someone should study my cat" does not pass.
INTENT_CONTEXT = (
    "research",
    "researchers",
    "scientists",
    "trial",
    "trials",
    "RCT",
    "clinical",
    "placebo",
    "cohort",
    "lab",
    "labs",
    "dataset",
    "peer reviewed",
)
# Posts by accounts outside the watchlist with fewer followers are not judged.
MIN_FOLLOWERS = 10_000
# Ask X for verified accounts only. Cuts the bill, misses unverified scientists.
VERIFIED_ONLY = False

# --- Grok -----------------------------------------------------------------------

# Grok searches X by meaning, which finds wishes that share no phrase with the
# list above. Each topic is one request: Grok runs several searches and names
# up to GROK_MAX_POSTS_PER_TOPIC posts, which the run reads from X and judges
# like any other post. In live runs a topic cost $1 to $3.
GROK_TOPICS = (
    "ageing, longevity and healthspan",
    "biology, biotech and drug discovery",
    "medicine, clinical trials and treatments that have not been tested properly",
    "neuroscience, mental health and psychiatry",
    "nutrition, metabolism, sleep and exercise",
    "how science is funded, reviewed and replicated",
    "AI used to do or check scientific research",
    "physics, energy, climate and materials",
)
GROK_MODEL = "grok-4.7"
# How far back Grok looks: the first Grok run ever reaches back further, since
# a wish from two months ago is still a reason to write to someone.
GROK_FIRST_RUN_DAYS = 90
GROK_DAYS = 3
GROK_MAX_POSTS_PER_TOPIC = 25
# Rounds of searching per topic. It did not lower the cost in a live test.
GROK_MAX_TURNS = 5

# --- Claude ---------------------------------------------------------------------

CLASSIFIER_BATCH_SIZE = 20
CLASSIFIER_MAX_TOKENS = 16_000
# A batch that fails is tried once more before it is skipped.
CLASSIFIER_BATCH_ATTEMPTS = 2
# The feature its model calls are recorded under in ``LLMUsageEvent``.
USAGE_FEATURE = "prospect_signals"

# --- Runs -----------------------------------------------------------------------

# A run's time in all, from when it was asked for. A first run reads about
# 1,200 posts (60 model batches) and Grok's topics take minutes each.
RUN_SECONDS = 55 * 60
# Kept back to write the run's results: no batch starts with less left.
CLOSING_SECONDS = 3 * 60
