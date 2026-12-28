"""Carelink Token Generator - Web UI Server."""

import json
import logging
import os
import socket
import subprocess
import threading

from carelink_auth import CarelinkAuth
from flask import Flask, jsonify, render_template, request

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# Global state
auth_status = {
    "status": "idle",  # idle, running, success, error
    "message": "",
    "token_file": None,
}
auth_thread = None


def redacted_exception(error: Exception) -> Exception:
    """Keep the stack without including browser input or provider responses."""
    return Exception(type(error).__name__).with_traceback(error.__traceback__)


# Read region from options
def get_region():
    """Get region from add-on options."""
    options_file = "/data/options.json"
    if os.path.exists(options_file):
        with open(options_file) as f:
            options = json.load(f)
            return options.get("region", "eu")
    return "eu"


# Output path for logindata.json
def get_output_path():
    """Get the output path for logindata.json."""
    # Save directly to HA config directory (where integration looks first)
    ha_config = "/homeassistant"
    return os.path.join(ha_config, "carelink_logindata.json")


@app.route("/")
def index():
    """Render the main page."""
    region = get_region()
    return render_template("index.html", region=region)


@app.route("/status")
def status():
    """Get current authentication status."""
    return jsonify(auth_status)


@app.route("/start", methods=["POST"])
def start_auth():
    """Start the authentication process."""
    global auth_thread, auth_status

    if auth_status["status"] == "running":
        return jsonify({"error": "Authentication already in progress"}), 400

    auth_status = {
        "status": "running",
        "message": "Starting authentication...",
        "token_file": None,
    }

    region = get_region()
    output_path = get_output_path()

    def run_auth():
        global auth_status
        try:
            auth = CarelinkAuth(region=region, output_file=output_path)
            auth_status["message"] = "Opening browser for login..."

            result = auth.login()

            if result:
                auth_status = {
                    "status": "success",
                    "message": f"Login successful! Token saved to {output_path}",
                    "token_file": output_path,
                }
            else:
                auth_status = {
                    "status": "error",
                    "message": "Login failed. Please try again.",
                    "token_file": None,
                }
        except Exception as error:
            logger.error(
                "Authentication error",
                exc_info=redacted_exception(error),
            )
            auth_status = {
                "status": "error",
                "message": "An internal error occurred during authentication. Please try again.",
                "token_file": None,
            }

    auth_thread = threading.Thread(target=run_auth, daemon=True)
    auth_thread.start()

    return jsonify({"status": "started"})


@app.route("/reset", methods=["POST"])
def reset():
    """Reset the authentication status."""
    global auth_status
    auth_status = {"status": "idle", "message": "", "token_file": None}
    return jsonify({"status": "reset"})


@app.route("/send-text", methods=["POST"])
def send_text():
    """Send text to the active window using xdotool."""
    try:
        data = request.get_json()
        text = data.get("text", "")
        if not text:
            return jsonify({"status": "error", "message": "No text provided"}), 400

        # Use xdotool to type the text into the active window
        env = os.environ.copy()
        env["DISPLAY"] = ":99"
        subprocess.run(["xdotool", "type", "--", text], env=env, check=True)

        return jsonify({"status": "ok"})
    except Exception as error:
        logger.error("Failed to send text", exc_info=redacted_exception(error))
        return jsonify({"status": "error", "message": "Failed to send text"}), 500


@app.route("/local-ip")
def local_ip():
    """Get the local IP address of the container/host."""
    try:
        # Try to get local IP by connecting to an external address
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return jsonify({"ip": ip})
    except OSError:
        return jsonify({"ip": None})


if __name__ == "__main__":
    # Only allow connections from ingress
    app.run(host="0.0.0.0", port=8099)
