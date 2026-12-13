# SocialAutoPost

SocialAutoPost is an open-source Python worker for forwarding Telegram posts to other social platforms. It supports text, images, albums and video, with platform-specific formatting and delivery state tracking.

## Supported destinations

- **VK:** posts, media, optional stories, and community-related publication helpers.
- **MAX:** posts and media through the configured MAX API credentials.
- **Telegram:** optional protected-channel and public-channel relay.
- **X (Twitter):** optional publishing via the X API and OAuth 2.0. X is disabled by default; API billing or permissions may apply.

The service uses Telegram as its content source and runs as a long-lived worker. Destination-specific features require valid credentials and platform permissions.

## Requirements

- Python 3.12 or Docker
- A Telegram account/application with appropriate access to the source channel, or the supported bot-based protected mode
- API access to whichever destination platforms you enable
- Durable storage for delivery checkpoints (`DATA_DIR`)

## Quick start

```bash
git clone https://github.com/Solnyshco-gif/SocialAutoPost.git
cd SocialAutoPost
python -m venv .venv
# Activate the virtual environment before installing dependencies.
pip install -r requirements.txt
cp .env.example .env
# Edit .env locally. Never commit it.
python tg_to_both.py
```

On Windows PowerShell, create `.env` using `Copy-Item .env.example .env`, then activate with `.venv\Scripts\Activate.ps1`.

For Docker/Deplexo, use the included `Dockerfile` and `deplexo.yaml`, and set the variables in your hosting provider's secret environment configuration. Persist `DATA_DIR` between redeploys. The default worker is `tg_to_both.py`.

## Configuration

All private credentials must come from environment variables, never from committed files. See [`.env.example`](.env.example). The exact variables depend on which features you enable. For X authorization instructions, see [X_SETUP.md](X_SETUP.md).

For a source using a public Telegram channel, configure `TG_API_ID`, `TG_API_HASH`, the relevant Telegram session credentials, and `TG_CHANNEL`. To enable destinations, supply their platform credentials and relevant IDs. Make sure your account is allowed to read and publish the content you use.

**Important:** Do not start multiple workers on the same Telegram account/state directory at the same time. Automatic retries can encounter unknown delivery states after network failures. Check destination posts before confirming or retrying pending items. For operational recovery and release history, see [the Russian changelog](docs/CHANGELOG_RU.md).

## Optional image branding

Image branding is disabled by default. To enable it, place your own `channel_logo.png` in the project root and set `IMAGE_LOGO_ENABLED=1`. The logo is intentionally not distributed with the public project; contributors should use artwork they have permission to publish.

## Tests

```bash
pip install pytest
python -m pytest -q
```

Tests use mocks or offline fixtures; they are not a substitute for real platform integration tests.

## Repository layout

- `tg_to_both.py`: main worker and delivery queues.
- `tg_to_vk.py`: VK-specific legacy worker.
- `tg_protected_bridge.py`, `start_protected.py`: protected Telegram relay.
- `vk_story_mobile_style.py`, `image_branding.py`, `video_media.py`: story and media helpers.
- `x_autopost.py`, `x_authorize.py`: optional X integration and local OAuth setup.
- `test_*.py`: automated offline tests.
- `docs/`: Russian operational documentation and release notes.

## Security and contributions

Never publish `.env`, `x_credentials.env`, session files, browser cookies, exported cURL files, access tokens, or runtime databases. See [SECURITY.md](SECURITY.md) for reporting and [CONTRIBUTING.md](CONTRIBUTING.md) to contribute.

The repository includes an MIT license. Third-party APIs and media content remain subject to their own terms and rights.