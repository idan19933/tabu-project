from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    DATABASE_URL: str
    ANTHROPIC_API_KEY: str = ""
    PORT: int = 8000
    UPLOAD_DIR: str = "uploads"
    PLANS_OUTPUT_DIR: str = "plans_output"

    # Mailbox the נסח PDFs are emailed to (for the email-fetch ingester).
    # For Gmail use an App Password (Account → Security → App passwords; needs 2FA).
    NESACH_IMAP_HOST: str = "imap.gmail.com"
    NESACH_IMAP_USER: str = ""
    NESACH_IMAP_PASS: str = ""

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


settings = Settings()
