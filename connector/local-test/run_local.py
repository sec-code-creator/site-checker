"""Run rabbit_consumer.py against the local test broker.

Points the consumer at files in this folder instead of /opt and /var, then runs
it exactly as the service would. rabbit_consumer.py itself is not changed.
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))  # the folder containing rabbit_consumer.py
os.chdir(HERE)  # so the relative cert paths in .env resolve to ./certs

import rabbit_consumer  # noqa: E402

rabbit_consumer.ENV_FILE = os.path.join(HERE, ".env")
rabbit_consumer.LOG_FILE = os.path.join(HERE, "consumer.log")
rabbit_consumer.MESSAGE_DIR = os.path.join(HERE, "messages")

rabbit_consumer.main()
