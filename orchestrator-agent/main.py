import asyncio
import csv
import io
import json
import os
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Any, Literal

from agent_framework import (  # Core workflow primitives used to assemble the graph
    Agent,
    AgentExecutor,
    AgentExecutorRequest,  # Message bundle sent to an AgentExecutor
    AgentExecutorResponse,  # Result returned by an AgentExecutor
    Case,
    Default,  # Default branch when no cases match
    Executor,
    Message,
    WorkflowBuilder,  # Fluent builder for assembling the graph
    WorkflowContext,  # Per-run context and event bus
    executor,  # Decorator to turn a function into a workflow executor
    handler,  # Decorator to register a message handler on an Executor class
    response_handler,  # Decorator to register a handler for external (human) responses
)
from agent_framework.foundry import FoundryChatClient
from agent_framework.openai import OpenAIChatOptions  # Structured-output options for chat models
from azure.identity import AzureCliCredential  # Uses your az CLI login for credentials
from dotenv import load_dotenv
from pydantic import BaseModel  # Structured outputs with validation
from typing_extensions import Never

# Load environment variables from .env file
load_dotenv()

"""
Reconcile a CSV of capital-market security trades against an in-memory securities master.

The workflow loads the trades, validates each row against reference data, then routes with a
switch-case group:
- If every trade matches and can be completed, the workflow finalizes immediately.
- If any trade mismatches, a "fix suggestion" agent proposes field-level corrections to the CSV,
  then a human-in-the-loop step lets a person approve, deny, or modify those corrections before the
  reconciled CSV is emitted.

Purpose:
Demonstrate deterministic routing with switch-case edges plus an external (human) approval gate. Show
how to:
- Load input once, validate it against an in-memory data store, and pass typed payloads between steps.
- Ask an agent for structured JSON suggestions (validated with Pydantic) when data does not reconcile.
- Suspend the workflow with ctx.request_info() and resume it with run(responses=...) once a human decides.

Prerequisites:
- FOUNDRY_PROJECT_ENDPOINT must be your Azure AI Foundry Agent Service (V2) project endpoint.
- FOUNDRY_MODEL must name a deployed chat model.
- Azure CLI login (az login) for AzureCliCredential.
- A trades CSV at samples/trades.csv (or accept the inline fallback rows).
"""


# ---------------------------------------------------------------------------
# In-memory data store: the "golden" securities master and reference lists.
# A trade only reconciles if it agrees with these records.
# ---------------------------------------------------------------------------
SECURITY_MASTER: dict[str, dict[str, Any]] = {
    "AAPL": {"cusip": "037833100", "currency": "USD", "last_price": 195.00, "settlement_days": 2},
    "MSFT": {"cusip": "594918104", "currency": "USD", "last_price": 415.00, "settlement_days": 2},
    "TSLA": {"cusip": "88160R101", "currency": "USD", "last_price": 250.00, "settlement_days": 2},
}

VALID_COUNTERPARTIES = {"GSCO", "MSCO", "JPMS", "CITI"}
VALID_SIDES = {"BUY", "SELL"}
PRICE_TOLERANCE = 0.05  # Executed price must be within +/-5% of the master last price.

TRADES_STATE_KEY = "trades"  # Shared-state key holding {trade_id: Trade}.


@dataclass
class Trade:
    """In-memory record of a single security trade parsed from the CSV."""

    trade_id: str
    symbol: str
    cusip: str
    side: str
    quantity: int
    price: float
    currency: str
    trade_date: str
    settlement_date: str
    counterparty: str


@dataclass
class TradeIssue:
    """A single reconciliation problem found on a trade."""

    trade_id: str
    field: str
    value: str
    detail: str


class FieldSuggestion(BaseModel):
    """One proposed change to a single field of a single trade."""

    trade_id: str
    field: str
    current_value: str
    suggested_value: str
    reason: str


@dataclass
class ValidationReport:
    """Outcome of validating every trade against the securities master."""

    valid_ids: list[str] = field(default_factory=list)
    invalid_ids: list[str] = field(default_factory=list)
    issues: list[TradeIssue] = field(default_factory=list)

    @property
    def has_mismatches(self) -> bool:
        return bool(self.invalid_ids)


@dataclass
class SuggestionSet:
    """Field-level corrections proposed by the fix-suggestion agent, carried through the graph."""

    suggestions: list[FieldSuggestion] = field(default_factory=list)


@dataclass
class ApprovalRequest:
    """Payload surfaced to the human for approve / deny / modify decisions."""

    suggestions: list[FieldSuggestion]
    issues: list[TradeIssue]


class SuggestionResponse(BaseModel):
    """Structured output returned by the fix-suggestion agent."""

    suggestions: list[FieldSuggestion]


class HumanDecision(BaseModel):
    """The human's verdict on the proposed corrections, supplied via run(responses=...)."""

    action: Literal["approve", "deny", "modify"]
    # When action == "modify", these replace the agent's suggestions wholesale.
    modified_suggestions: list[FieldSuggestion] = []


# ---------------------------------------------------------------------------
# Validation against the in-memory data store.
# ---------------------------------------------------------------------------
def _expected_settlement(trade_date: str, settlement_days: int) -> str:
    # Simplified T+N using calendar days (a production system would use a business calendar).
    return (date.fromisoformat(trade_date) + timedelta(days=settlement_days)).isoformat()


def validate_trade(trade: Trade) -> list[TradeIssue]:
    """Check one trade against the securities master and reference lists."""
    issues: list[TradeIssue] = []
    master = SECURITY_MASTER.get(trade.symbol)

    if master is None:
        issues.append(
            TradeIssue(trade.trade_id, "symbol", trade.symbol, "Symbol not found in securities master.")
        )
    else:
        if trade.cusip != master["cusip"]:
            issues.append(
                TradeIssue(
                    trade.trade_id, "cusip", trade.cusip,
                    f"CUSIP does not match master value {master['cusip']} for {trade.symbol}.",
                )
            )
        if trade.currency != master["currency"]:
            issues.append(
                TradeIssue(
                    trade.trade_id, "currency", trade.currency,
                    f"Currency should be {master['currency']} for {trade.symbol}.",
                )
            )
        low = master["last_price"] * (1 - PRICE_TOLERANCE)
        high = master["last_price"] * (1 + PRICE_TOLERANCE)
        if not (low <= trade.price <= high):
            issues.append(
                TradeIssue(
                    trade.trade_id, "price", f"{trade.price}",
                    f"Price outside +/-{int(PRICE_TOLERANCE * 100)}% of last price "
                    f"{master['last_price']:.2f} (expected {low:.2f}-{high:.2f}).",
                )
            )
        expected_settle = _expected_settlement(trade.trade_date, master["settlement_days"])
        if trade.settlement_date != expected_settle:
            issues.append(
                TradeIssue(
                    trade.trade_id, "settlement_date", trade.settlement_date,
                    f"Settlement should be T+{master['settlement_days']} ({expected_settle}).",
                )
            )

    if trade.side not in VALID_SIDES:
        issues.append(
            TradeIssue(trade.trade_id, "side", trade.side, f"Side must be one of {sorted(VALID_SIDES)}.")
        )
    if trade.quantity <= 0:
        issues.append(
            TradeIssue(trade.trade_id, "quantity", f"{trade.quantity}", "Quantity must be a positive number.")
        )
    if trade.counterparty not in VALID_COUNTERPARTIES:
        issues.append(
            TradeIssue(
                trade.trade_id, "counterparty", trade.counterparty,
                f"Counterparty not in approved list {sorted(VALID_COUNTERPARTIES)}.",
            )
        )
    return issues


def _parse_trades(csv_text: str) -> list[Trade]:
    reader = csv.DictReader(io.StringIO(csv_text))
    trades: list[Trade] = []
    for row in reader:
        trades.append(
            Trade(
                trade_id=row["trade_id"].strip(),
                symbol=row["symbol"].strip(),
                cusip=row["cusip"].strip(),
                side=row["side"].strip().upper(),
                quantity=int(row["quantity"]),
                price=float(row["price"]),
                currency=row["currency"].strip().upper(),
                trade_date=row["trade_date"].strip(),
                settlement_date=row["settlement_date"].strip(),
                counterparty=row["counterparty"].strip().upper(),
            )
        )
    return trades


def _trades_to_csv(trades: list[Trade]) -> str:
    fieldnames = [
        "trade_id", "symbol", "cusip", "side", "quantity", "price",
        "currency", "trade_date", "settlement_date", "counterparty",
    ]
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fieldnames)
    writer.writeheader()
    for trade in trades:
        writer.writerow(asdict(trade))
    return buffer.getvalue().strip()


# ---------------------------------------------------------------------------
# Workflow executors.
# ---------------------------------------------------------------------------
@executor(id="load_and_validate")
async def load_and_validate(csv_text: str, ctx: WorkflowContext[ValidationReport]) -> None:
    # Parse the CSV once, keep the trades in shared state, and validate every row against the data store.
    trades = _parse_trades(csv_text)
    ctx.set_state(TRADES_STATE_KEY, {t.trade_id: t for t in trades})

    report = ValidationReport()
    for trade in trades:
        issues = validate_trade(trade)
        if issues:
            report.invalid_ids.append(trade.trade_id)
            report.issues.extend(issues)
        else:
            report.valid_ids.append(trade.trade_id)

    await ctx.send_message(report)


@executor(id="finalize_matched")
async def finalize_matched(report: ValidationReport, ctx: WorkflowContext[Never, str]) -> None:
    # Clean path: everything reconciled, emit the confirmed CSV.
    if report.has_mismatches:
        raise RuntimeError("This executor should only handle fully matched reports.")
    trades: dict[str, Trade] = ctx.get_state(TRADES_STATE_KEY)
    csv_out = _trades_to_csv(list(trades.values()))
    await ctx.yield_output(
        f"All {len(report.valid_ids)} trades reconciled and ready to complete.\n\n{csv_out}"
    )


@executor(id="request_suggestions")
async def request_suggestions(report: ValidationReport, ctx: WorkflowContext[AgentExecutorRequest]) -> None:
    # Mismatch path: hand the offending trades, their issues, and the relevant master data to the agent.
    if not report.has_mismatches:
        raise RuntimeError("This executor should only handle reports with mismatches.")
    trades: dict[str, Trade] = ctx.get_state(TRADES_STATE_KEY)

    invalid_trades = [asdict(trades[tid]) for tid in report.invalid_ids]
    issues = [asdict(issue) for issue in report.issues]
    reference = {sym: SECURITY_MASTER[sym] for sym in SECURITY_MASTER}

    prompt = (
        "The following capital-market security trades failed reconciliation against the securities master. "
        "Propose field-level corrections so each trade can be completed. Only change fields that are wrong, "
        "and base every correction on the reference data provided. If a trade cannot be fixed from the "
        "reference data (for example an unknown symbol), leave it out.\n\n"
        f"Invalid trades:\n{json.dumps(invalid_trades, indent=2)}\n\n"
        f"Reconciliation issues:\n{json.dumps(issues, indent=2)}\n\n"
        f"Securities master reference:\n{json.dumps(reference, indent=2)}\n\n"
        f"Valid counterparties: {sorted(VALID_COUNTERPARTIES)}\n"
        f"Valid sides: {sorted(VALID_SIDES)}"
    )
    await ctx.send_message(
        AgentExecutorRequest(messages=[Message("user", contents=[prompt])], should_respond=True)
    )


@executor(id="parse_suggestions")
async def parse_suggestions(response: AgentExecutorResponse, ctx: WorkflowContext[SuggestionSet]) -> None:
    # Validate the agent JSON into typed suggestions and forward them to the human-approval gate.
    parsed = SuggestionResponse.model_validate_json(response.agent_response.text)
    await ctx.send_message(SuggestionSet(suggestions=parsed.suggestions))


class HumanApprovalExecutor(Executor):
    """Human-in-the-loop gate. Suspends the workflow for approval, then applies the human's decision."""

    def __init__(self) -> None:
        super().__init__(id="human_approval")

    @handler
    async def request_approval(self, suggestion_set: SuggestionSet, ctx: WorkflowContext) -> None:
        # Surface the proposed corrections to an external system/human and pause until a decision arrives.
        trades: dict[str, Trade] = ctx.get_state(TRADES_STATE_KEY)
        issues: list[TradeIssue] = []
        for tid in {s.trade_id for s in suggestion_set.suggestions}:
            if tid in trades:
                issues.extend(validate_trade(trades[tid]))
        await ctx.request_info(
            ApprovalRequest(suggestions=suggestion_set.suggestions, issues=issues),
            response_type=HumanDecision,
        )

    @response_handler
    async def apply_decision(
        self,
        original_request: ApprovalRequest,
        decision: HumanDecision,
        ctx: WorkflowContext[Never, str],
    ) -> None:
        # Resume here once the human responds via run(responses=...).
        trades: dict[str, Trade] = ctx.get_state(TRADES_STATE_KEY)

        if decision.action == "deny":
            applied: list[FieldSuggestion] = []
        elif decision.action == "modify":
            applied = decision.modified_suggestions
        else:  # approve
            applied = original_request.suggestions

        for suggestion in applied:
            trade = trades.get(suggestion.trade_id)
            if trade is None or not hasattr(trade, suggestion.field):
                continue
            current = getattr(trade, suggestion.field)
            # Coerce the suggested string back to the field's original type.
            try:
                if isinstance(current, bool):
                    new_value: Any = suggestion.suggested_value.strip().lower() in {"true", "1", "yes"}
                elif isinstance(current, int):
                    new_value = int(suggestion.suggested_value)
                elif isinstance(current, float):
                    new_value = float(suggestion.suggested_value)
                else:
                    new_value = suggestion.suggested_value
            except ValueError:
                new_value = suggestion.suggested_value
            setattr(trade, suggestion.field, new_value)

        # Re-validate after applying whatever the human approved.
        still_invalid: list[str] = []
        for trade in trades.values():
            if validate_trade(trade):
                still_invalid.append(trade.trade_id)

        csv_out = _trades_to_csv(list(trades.values()))
        summary = (
            f"Human decision: {decision.action}. Applied {len(applied)} correction(s). "
            f"{len(trades) - len(still_invalid)}/{len(trades)} trades now reconcile."
        )
        if still_invalid:
            summary += f" Still unresolved: {', '.join(still_invalid)}."
        await ctx.yield_output(f"{summary}\n\n{csv_out}")


# ---------------------------------------------------------------------------
# Agents.
# ---------------------------------------------------------------------------
def create_fix_suggestion_agent() -> Agent:
    """Create the agent that proposes CSV corrections for mismatched trades."""
    return Agent(
        client=FoundryChatClient(
            project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
            model=os.environ["FOUNDRY_MODEL"],
            credential=AzureCliCredential(),
        ),
        instructions=(
            "You are a capital-markets trade reconciliation assistant. Given invalid security trades, the "
            "reconciliation issues found, and the securities master reference data, propose the minimal set of "
            "field-level corrections that would let each trade complete. Always return JSON matching the schema: "
            "a 'suggestions' array where each item has 'trade_id', 'field', 'current_value', 'suggested_value', "
            "and 'reason'. Only correct fields that are wrong, and never invent values that contradict the "
            "reference data."
        ),
        name="fix_suggestion_agent",
        default_options=OpenAIChatOptions[Any](response_format=SuggestionResponse),
    )


# ---------------------------------------------------------------------------
# Console helper: turn a pending ApprovalRequest into a HumanDecision.
# ---------------------------------------------------------------------------
def prompt_human(request: ApprovalRequest) -> HumanDecision:
    print("\n=== Human review required: proposed CSV corrections ===")
    if not request.suggestions:
        print("The agent could not propose any corrections from the reference data.")
        return HumanDecision(action="deny")

    for i, s in enumerate(request.suggestions, start=1):
        print(f"  {i}. [{s.trade_id}] {s.field}: '{s.current_value}' -> '{s.suggested_value}'  ({s.reason})")

    choice = input("\nApprove, deny, or modify these changes? [approve/deny/modify]: ").strip().lower()
    if choice == "deny":
        return HumanDecision(action="deny")
    if choice == "modify":
        modified: list[FieldSuggestion] = []
        print("Enter a new suggested value for each change (blank = keep, '-' = drop this change):")
        for s in request.suggestions:
            entry = input(f"  [{s.trade_id}] {s.field} (current suggestion '{s.suggested_value}'): ").strip()
            if entry == "-":
                continue
            modified.append(s if entry == "" else s.model_copy(update={"suggested_value": entry}))
        return HumanDecision(action="modify", modified_suggestions=modified)
    return HumanDecision(action="approve")


async def main() -> None:
    """Build and run the trade reconciliation workflow with a human-in-the-loop approval gate."""
    fix_suggestion_agent = AgentExecutor(create_fix_suggestion_agent())
    human_approval = HumanApprovalExecutor()

    # load -> validate -> switch (matched vs mismatched)
    #   matched    -> finalize_matched (yields the confirmed CSV)
    #   mismatched -> suggestion agent -> parse -> human approval -> yields reconciled CSV
    workflow = (
        WorkflowBuilder(start_executor=load_and_validate)
        .add_switch_case_edge_group(
            load_and_validate,
            [
                Case(
                    condition=lambda r: isinstance(r, ValidationReport) and not r.has_mismatches,
                    target=finalize_matched,
                ),
                Default(target=request_suggestions),
            ],
        )
        .add_edge(request_suggestions, fix_suggestion_agent)
        .add_edge(fix_suggestion_agent, parse_suggestions)
        .add_edge(parse_suggestions, human_approval)
        .build()
    )

    # Read the trades CSV if available. Otherwise fall back to a small inline sample.
    csv_path = os.path.join(os.path.dirname(os.path.realpath(__file__)), "samples", "trades.csv")
    if os.path.exists(csv_path):
        with open(csv_path, encoding="utf-8") as f:  # noqa: ASYNC230
            csv_text = f.read()
    else:
        print(f"Unable to find {csv_path}, using default trades.")
        csv_text = (
            "trade_id,symbol,cusip,side,quantity,price,currency,trade_date,settlement_date,counterparty\n"
            "T1001,AAPL,037833100,BUY,100,196.50,USD,2026-07-06,2026-07-08,GSCO\n"
            "T1003,TSLA,88160R101,BUY,200,250.00,EUR,2026-07-06,2026-07-08,JPMS\n"
        )

    result = await workflow.run(csv_text)

    # Human-in-the-loop resume loop: keep answering pending approval requests until none remain.
    while True:
        requests = result.get_request_info_events()
        if not requests:
            break
        responses: dict[str, HumanDecision] = {}
        for event in requests:
            responses[event.request_id] = prompt_human(event.data)
        result = await workflow.run(responses=responses)

    for output in result.get_outputs():
        print(f"\nWorkflow output:\n{output}")


if __name__ == "__main__":
    asyncio.run(main())
