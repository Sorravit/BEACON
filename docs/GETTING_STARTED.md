# Getting Started

## Installation

Requires [uv](https://docs.astral.sh/uv/) and Python 3.15 (pinned in `.python-version`;
uv installs it automatically if it's missing).

```bash
cd /Users/sorravit/sandbox/beacon
uv sync
cp .env.example .env
# Edit .env with your API key
```

## Basic Usage

### Chat Mode
```bash
uv run main.py
```
Interactive conversation with the AI.

### Task Mode (with Human Intervention Support)
```bash
python scripts/run_interactive_task.py "your task description"
```
Single task execution. The browser stays open so you can handle CAPTCHA, login, or other manual steps as needed. Perfect for tasks requiring human intervention.

### Agent Mode
```bash
python scripts/run_agent.py "your task description"
```
Autonomous multi-step execution.

## Configuration

Edit `main.py` lines 22-50:

```python
MAX_TOOL_ITERATIONS = 1000        # Max tool calls per message
MAX_CONVERSATION_TOKENS = 150000  # Conversation memory limit  
DEFAULT_MODEL = "gpt-3.5-turbo"   # AI model
```

## Common Issues

**"Maximum iterations reached"**
- Increase `MAX_TOOL_ITERATIONS` in main.py
- Or just continue: say "continue" to the AI

**"Prompt too long"**
- Automatically handled by token trimming
- Adjust `MAX_CONVERSATION_TOKENS` if needed

**Session timeout**
- Refresh page and continue manually

## Next Steps

- Read [Configuration](CONFIGURATION.md) for detailed settings
- Check [Troubleshooting](TROUBLESHOOTING.md) for issues