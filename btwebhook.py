#!/usr/bin/env python3
import base64
import json
import logging
import os
from urllib.parse import parse_qs

import braintree
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

CHANNEL_ID = os.environ.get("SLACK_CHANNEL_ID")
SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN")
BT_MERCHANT_ID = os.environ.get("BT_MERCHANT_ID")
BT_PUBLIC_KEY = os.environ.get("BT_PUBLIC_KEY")
BT_PRIVATE_KEY = os.environ.get("BT_PRIVATE_KEY")
BT_ENV = os.environ.get("BT_ENV", "production").lower()

slack_client = WebClient(token=SLACK_BOT_TOKEN) if SLACK_BOT_TOKEN else None

SUBSCRIPTION_EVENTS = {
    braintree.WebhookNotification.Kind.SubscriptionWentActive,
    braintree.WebhookNotification.Kind.SubscriptionCanceled,
    braintree.WebhookNotification.Kind.SubscriptionWentPastDue,
    braintree.WebhookNotification.Kind.SubscriptionChargedUnsuccessfully,
    braintree.WebhookNotification.Kind.SubscriptionChargedSuccessfully,
}


def response(status_code: int, message: str) -> dict:
    return {
        "statusCode": status_code,
        "body": json.dumps({"message": message}),
    }


def get_gateway() -> braintree.BraintreeGateway:
    missing = [
        name
        for name, value in (
            ("BT_MERCHANT_ID", BT_MERCHANT_ID),
            ("BT_PUBLIC_KEY", BT_PUBLIC_KEY),
            ("BT_PRIVATE_KEY", BT_PRIVATE_KEY),
        )
        if not value
    ]
    if missing:
        raise RuntimeError(
            f"Missing required Braintree environment variables: {', '.join(missing)}"
        )

    environment = (
        braintree.Environment.Sandbox
        if BT_ENV == "sandbox"
        else braintree.Environment.Production
    )

    return braintree.BraintreeGateway(
        braintree.Configuration(
            environment,
            merchant_id=BT_MERCHANT_ID,
            public_key=BT_PUBLIC_KEY,
            private_key=BT_PRIVATE_KEY,
        )
    )


def post_to_slack(message: str) -> None:
    if not CHANNEL_ID:
        raise RuntimeError("Missing required environment variable: SLACK_CHANNEL_ID")
    if not slack_client:
        raise RuntimeError("Missing required environment variable: SLACK_BOT_TOKEN")

    result = slack_client.chat_postMessage(channel=CHANNEL_ID, text=message)
    logger.info("Posted Slack message: %s", result["ts"])


def customer_display(customer_details) -> tuple[str, str]:
    if not customer_details:
        return "Unknown customer", "unknown email"

    first_name = (customer_details.first_name or "").strip()
    last_name = (customer_details.last_name or "").strip()
    full_name = " ".join(part for part in (first_name, last_name) if part).strip()

    return full_name or "Unknown customer", customer_details.email or "unknown email"


def format_date(value) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value or "unknown")


def join_details(parts: list[str]) -> str:
    return " | ".join(part for part in parts if part)


def handle_settlement_failure(webhook_notification, kind: str) -> None:
    transaction = getattr(webhook_notification, "transaction", None)
    if not transaction:
        raise ValueError(f"{kind} webhook did not include a transaction")

    answer = transaction.processor_response_type or "unknown response type"
    reason = transaction.processor_response_text or "unknown reason"
    details = transaction.additional_processor_response or "no extra details"
    who, email = customer_display(transaction.customer_details)
    gateway_rejection = transaction.gateway_rejection_reason

    message = (
        f"Braintree reports {kind}, {answer} due to {reason} ({details}) "
        f"for {who} mailto:{email}."
    )
    if gateway_rejection:
        message += f" Gateway rejection: {gateway_rejection}."

    logger.info(message)
    post_to_slack(message)


def handle_subscription_event(webhook_notification, kind: str) -> None:
    subscription = getattr(webhook_notification, "subscription", None)
    if not subscription:
        raise ValueError(f"{kind} webhook did not include a subscription")

    plan = subscription.plan_id or "unknown plan"
    subscription_id = getattr(subscription, "id", None) or "unknown subscription"
    status = getattr(subscription, "status", None) or "unknown status"
    overdue = subscription.days_past_due or 0
    price = subscription.price
    price_display = f"${price}" if price is not None else "unknown price"
    next_billing_date = format_date(getattr(subscription, "next_billing_date", None))
    billing_period_start = format_date(
        getattr(subscription, "billing_period_start_date", None)
    )
    billing_period_end = format_date(
        getattr(subscription, "billing_period_end_date", None)
    )
    next_bill_amount = getattr(subscription, "next_bill_amount", None)
    next_bill_display = (
        f"${next_bill_amount}" if next_bill_amount is not None else "unknown next bill"
    )

    transaction = subscription.transactions[0] if subscription.transactions else None
    who, email = customer_display(
        transaction.customer_details if transaction else None
    )
    transaction_id = getattr(transaction, "id", None) or "n/a"
    transaction_status = getattr(transaction, "status", None) or "n/a"
    transaction_amount = getattr(transaction, "amount", None)
    transaction_amount_display = (
        f"${transaction_amount}" if transaction_amount is not None else "n/a"
    )

    summary = (
        f"Braintree reports {kind} for subscriber {who} mailto:{email}. "
        f"Subscription {subscription_id} on plan {plan} is {status} at {price_display}."
    )
    details = [
        f"next bill {next_bill_display} on {next_billing_date}",
        f"billing period {billing_period_start} to {billing_period_end}",
        f"transaction {transaction_id} status {transaction_status} amount {transaction_amount_display}",
    ]

    message = f"{summary} {join_details(details)}."
    if overdue > 0:
        message += f" {overdue} days overdue."

    logger.info(message)
    post_to_slack(message)


def parse_webhook_fields(event: dict) -> tuple[str, str]:
    body = event.get("body")
    if not body:
        raise ValueError("Missing event body")

    is_base64_encoded = event.get("isBase64Encoded", False)
    if is_base64_encoded:
        try:
            body = base64.b64decode(body).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("Event body is not valid base64-encoded UTF-8") from exc

    params = parse_qs(body, keep_blank_values=True)
    bt_signature = params.get("bt_signature", [None])[0]
    bt_payload = params.get("bt_payload", [None])[0]

    if not bt_signature or not bt_payload:
        raise ValueError("Missing bt_signature and/or bt_payload in request body")

    return bt_signature, bt_payload


def lambda_handler(event, context):
    del context  # Unused in this Lambda handler.

    logger.debug("Received event: %s", json.dumps(event))

    try:
        bt_signature, bt_payload = parse_webhook_fields(event)
        webhook_notification = get_gateway().webhook_notification.parse(
            bt_signature, bt_payload
        )
        kind = webhook_notification.kind
        logger.info("Received Braintree webhook kind=%s", kind)

        post_to_slack(f"Braintree sent {kind} event.")

        if kind == braintree.WebhookNotification.Kind.Check:
            logger.info("Handled webhook test event.")
            return response(200, "Handled a webhook test event.")

        if kind in SUBSCRIPTION_EVENTS:
            handle_subscription_event(webhook_notification, kind)
            logger.info("Handled subscription event %s.", kind)
            return response(200, f"Handled the {kind} event.")

        if kind == braintree.WebhookNotification.Kind.TransactionSettlementDecline:
            handle_settlement_failure(webhook_notification, kind)
            logger.info("Handled settlement event %s.", kind)
            return response(200, f"Handled the {kind} event.")

        logger.info("Ignoring unsupported event %s.", kind)
        return response(200, f"Unsupported event {kind}")

    except ValueError as exc:
        logger.error("Invalid webhook request: %s", exc)
        return response(400, str(exc))
    except SlackApiError as exc:
        logger.error("Slack API error: %s", exc)
        return response(500, f"Slack error: {exc}")
    except Exception as exc:
        logger.exception("Unexpected webhook processing error")
        return response(500, str(exc))
