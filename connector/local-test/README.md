# Testing the consumer locally

This runs a real RabbitMQ broker on your machine in Docker, set up like the real
one (TLS only, client certificate plus username and password). You then run the
consumer against it and push test messages to it.

Nothing here touches the real broker, `/opt/rabbit-consumer` or the systemd
service. Everything lives in this `local-test` folder.

**You need:** Docker, `openssl`, `curl` and Python 3 with `venv`
(on Ubuntu: `sudo apt install -y openssl curl python3-venv`).

**Files in this folder:**

| File | What it is |
|---|---|
| `rabbitmq.conf` | Settings for the test broker (TLS on port 5671, test login) |
| `.env` | Settings for the consumer, pointing at the test broker and test certificates |
| `run_local.py` | Runs `rabbit_consumer.py` with this folder's `.env`, log file and message folder |

You'll use two terminals: one runs the consumer, the other sends messages.

---

## 1. Go to this folder

```bash
cd ~/development/connector/local-test
```

Every command below is run from here.

## 2. Make test certificates

These stand in for your real internal CA, the broker's certificate and your
client certificate. They are for testing only and expire after 30 days.

```bash
mkdir -p certs && cd certs

# A test CA (stands in for your internal CA)
openssl req -x509 -newkey rsa:2048 -nodes -days 30 \
  -keyout ca.key -out ca.crt -subj "/CN=Local Test CA"

# The broker's certificate, signed by the test CA, valid for the name "localhost"
openssl req -newkey rsa:2048 -nodes \
  -keyout server.key -out server.csr -subj "/CN=localhost"
openssl x509 -req -days 30 -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -out server.crt -extfile <(printf "subjectAltName=DNS:localhost")

# Your client certificate, signed by the test CA
openssl req -newkey rsa:2048 -nodes \
  -keyout client.key -out client.csr -subj "/CN=rabbit-consumer"
openssl x509 -req -days 30 -in client.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -out client.crt

# Let the broker inside Docker read its key (fine for throwaway test keys only)
chmod 644 server.key

cd ..
```

You should now have `ca.crt`, `server.crt`, `server.key`, `client.crt` and
`client.key` (plus some leftover files) in `certs/`.

## 3. Start the broker

```bash
docker run -d --name rabbit-test \
  -p 5671:5671 -p 15672:15672 \
  -v "$PWD/rabbitmq.conf:/etc/rabbitmq/conf.d/90-local-test.conf:ro" \
  -v "$PWD/certs:/etc/rabbitmq/certs:ro" \
  rabbitmq:4-management
```

- Port **5671** is the TLS port the consumer connects to.
- Port **15672** is the management web page, `http://localhost:15672`. Log in
  as `testuser` / `testpass`.
- The first run downloads the image, which takes a minute.

Wait about 15 seconds for it to start, then check it's up:

```bash
docker logs rabbit-test 2>&1 | grep -E "started TLS|Server startup complete"
```

You should see a line with `started TLS (SSL) listener on [::]:5671` and
`Server startup complete`. If not, wait a little longer and run it again.

## 4. Create the test queue

The consumer reads from a queue but doesn't create one, the same as with the
real broker. This creates `test-queue`:

```bash
curl -u testuser:testpass -X PUT \
  -H "content-type: application/json" -d '{"durable": true}' \
  http://localhost:15672/api/queues/%2F/test-queue
```

No output means it worked. (`%2F` is `/`, the default vhost.)

## 5. Set up Python

```bash
python3 -m venv venv
venv/bin/pip install -r ../requirements.txt
```

## 6. Run the consumer (terminal 1)

```bash
venv/bin/python run_local.py
```

You should see:

```
... INFO rabbit_consumer: Loaded configuration from .../local-test/.env
... INFO rabbit_consumer: Connecting to localhost:5671 vhost='/' queue='test-queue'
... INFO rabbit_consumer: Consuming from 'test-queue' (prefetch=50)
```

`Consuming from` means TLS, the client certificate and the login all worked.
Leave it running.

## 7. Send messages (terminal 2)

Open a second terminal and `cd` to this folder again.

**One JSON message:**

```bash
curl -u testuser:testpass -X POST -H "content-type: application/json" \
  http://localhost:15672/api/exchanges/%2F/amq.default/publish \
  -d '{"routing_key": "test-queue", "payload": "{\"temp\": 21.5, \"sensor\": \"A1\"}", "payload_encoding": "string", "properties": {"content_type": "application/json", "message_id": "test-1"}}'
```

It prints `{"routed":true}`. In terminal 1 you'll see a `Saved message` line.

How it works: this sends the message through the broker's management web API,
which is the simplest way to publish without writing code. `amq.default` is the
built-in exchange that delivers a message straight to the queue named in
`routing_key`. `payload` is the message body, here a JSON string.

**Ten messages in a row:**

```bash
for i in $(seq 1 10); do
  curl -s -u testuser:testpass -X POST -H "content-type: application/json" \
    http://localhost:15672/api/exchanges/%2F/amq.default/publish \
    -d "{\"routing_key\": \"test-queue\", \"payload\": \"{\\\"reading\\\": $i}\", \"payload_encoding\": \"string\", \"properties\": {\"content_type\": \"application/json\"}}"
  echo
done
```

**A message that isn't JSON** (to see that it's still saved, not rejected):

```bash
curl -u testuser:testpass -X POST -H "content-type: application/json" \
  http://localhost:15672/api/exchanges/%2F/amq.default/publish \
  -d '{"routing_key": "test-queue", "payload": "just plain text", "payload_encoding": "string", "properties": {}}'
```

**Or use the web page:** open `http://localhost:15672`, go to **Queues and
Streams**, click **test-queue**, open **Publish message**, type a body in
**Payload** and click **Publish message**.

## 8. Check the results

**The saved messages:**

```bash
cat messages/*.jsonl
```

There should be one line per message, with your body in the `"body"` field.

**The queue is empty** (every message was taken and confirmed):

```bash
curl -s -u testuser:testpass http://localhost:15672/api/queues/%2F/test-queue | grep -o '"messages":[0-9]*'
```

It shows `"messages":0`. The broker refreshes these counts every few seconds, so
if you check straight after sending you may briefly see an older number.

**The log file:** `cat consumer.log`. Every 10 seconds there's a line like
`Stats: processed=12 failed=0`.

## 9. Optional: try things going wrong

**The broker goes away.** In terminal 2:

```bash
docker stop rabbit-test
```

Terminal 1 logs `Consumer error ... reconnecting in ...s` and retries with longer
and longer waits. Then:

```bash
docker start rabbit-test
```

Within about 30 seconds it logs `Consuming from 'test-queue'` again. Send
another message (step 7) to see it's working normally.

**Messages wait while the consumer is stopped.** Press Ctrl+C in terminal 1. It
logs `Received SIGINT, shutting down` and then `Consumer stopped`. Send a few
messages from terminal 2, then start the consumer again. They're all saved.

**The message file can't be written.** With the consumer running, make
today's message file read-only:

```bash
chmod 444 messages/*.jsonl
```

Send a message. Terminal 1 logs `Temporary failure ... requeueing and pausing`,
and the message goes back on the queue instead of being lost. The consumer keeps
retrying with longer and longer waits. Make the file writable again:

```bash
chmod 644 messages/*.jsonl
```

On its next retry it saves the message. Check with `tail -1 messages/*.jsonl`.

**A wrong certificate is refused.** Make a certificate signed by a different CA
and point the `.env` at it:

```bash
openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
  -keyout certs/rogue.key -out certs/rogue.crt -subj "/CN=rogue"
sed -i 's#certs/client\.#certs/rogue.#' .env
venv/bin/python run_local.py
```

It keeps logging `Consumer error: ... SSLV3_ALERT_BAD_CERTIFICATE` (or similar)
because the broker refuses a certificate its CA didn't sign. Press Ctrl+C, then put the `.env` back:

```bash
sed -i 's#certs/rogue\.#certs/client.#' .env
```

## 10. Clean up

```bash
docker rm -f rabbit-test           # stop and delete the broker
rm -rf certs messages venv consumer.log
```

The next time you run through this guide, you'll start from step 2. The
RabbitMQ image stays downloaded; remove it with `docker rmi rabbitmq:4-management`
if you want the disk space back.
