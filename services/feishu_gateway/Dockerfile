FROM freqtradeorg/freqtrade:2026.6

USER root
COPY services/feishu_gateway/requirements.txt /tmp/feishu-requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore \
    -r /tmp/feishu-requirements.txt

WORKDIR /app
COPY services/feishu_gateway/qtrader_feishu /app/qtrader_feishu

USER ftuser
ENTRYPOINT []
CMD ["python", "-m", "qtrader_feishu"]
