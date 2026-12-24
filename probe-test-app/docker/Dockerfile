FROM python:3.15.3-trixie

RUN useradd --user-group --system --no-log-init --create-home python
USER python
WORKDIR /home/python

COPY --chown=python:python requirements.txt requirements.txt
RUN pip install --user -r requirements.txt

ENV PATH="/home/python/.local/bin:${PATH}"

COPY --chown=python:python . .

ARG APP_VERSION=1
RUN printf '{"version": "%s"}\n' "$APP_VERSION" > version.json

EXPOSE 8080

CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--access-logfile", "-","probetest:app"]