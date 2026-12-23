# API Configuration for Breeze Connect
import os
from dotenv import load_dotenv

load_dotenv()

# Breeze API - Read strictly from local .env (never commit secrets)
BREEZE_API_KEY = os.getenv("BREEZE_API_KEY", "")
BREEZE_SECRET_KEY = os.getenv("BREEZE_SECRET_KEY", "")
BREEZE_SESSION_TOKEN = os.getenv("BREEZE_SESSION_TOKEN", "")

# Data source priority
DATA_SOURCES = ['breeze', 'yahoo', 'angel_one']

# API settings
RETRY_ATTEMPTS = 3
RETRY_DELAY = 1  # seconds
CACHE_DURATION = 5  # seconds
TIMEOUT = 30  # seconds
