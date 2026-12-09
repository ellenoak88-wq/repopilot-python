FROM repopilot-python:local
USER root
RUN python -m venv /opt/trial && /opt/trial/bin/pip install --disable-pip-version-check deepseek-harness-sdk==0.2.3a3
USER app
