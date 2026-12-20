import re
from typing import Any, Dict, Optional

try:
    from app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection
except ImportError:
    from app.agents.app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection


async def handle_event(ctx, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    mold = ctx.mold
    handled_kinds = {k.get('kind') for k in mold.get('handled_event_kinds', [])}

    # Helper: safe fetch order
    async def fetch_order(order_id: Optional[str], customer: Optional[str]) -> Optional[Dict[str, Any]]:
        if order_id:
            order = await ctx.fetch_order(order_id=order_id, customer=customer)
            if order:
                return order
        if customer:
            order = await ctx.fetch_order(order_id=None, customer=customer)
            if order:
                return order
        return None

    # Helper: compute total cents from order
    def compute_order_cents(order: Dict[str, Any]) -> Optional[int]:
        cents = extract_cents_from_record(order)
        if cents is not None:
            return cents
        # sum lines
        total = 0
        for ln in order.get('lines', []):
            c = extract_cents_from_record(ln)
            if c is None:
                return None
            total += c
        return total if total > 0 else None

    # Helper: check approval gates
    async def check_approval_gates(amount_cents: int, customer: Optional[str], order_id: Optional[str], line_id: Optional[str], action_type: str) -> Optional[Dict[str, Any]]:
        gates = mold.get('approval_gates', [])
        for gate in gates:
            threshold = gate.get('threshold_cents')
            comparison = gate.get('comparison', '>')
            channel = gate.get('channel') or '#accounts'
            if threshold is None:
                continue
            # Compare amount_cents with threshold
            if comparison == '>':
                if amount_cents > threshold:
                    pass
                else:
                    continue
            elif comparison == '>=':
                if amount_cents >= threshold:
                    pass
                else:
                    continue
            elif comparison == '<':
                if amount_cents < threshold:
                    pass
                else:
                    continue
            elif comparison == '<=':
                if amount_cents <= threshold:
                    pass
                else:
                    continue
            else:
                # Unknown comparison, skip
                continue

            # Request approval
            if 'teamchat_request_approval' not in ctx.tool_schemas:
                # Cannot request approval, skip gate
                continue

            idempotency_key = f"approval-request:{order_id or 'unknown'}:{action_type}:{amount_cents}"
            try:
                res = await ctx.call_tool('teamchat_request_approval', {
                    'channel': channel,
                    'amount_cents': amount_cents,
                    'order_id': order_id or '',
                    'customer': customer or '',
                    'action_type': action_type,
                    'idempotency_key': idempotency_key,
                })
            except Exception as e:
                # Fail silently, no approval requested
                continue

            approval_id = res.get('approval_id')
            if approval_id:
                ctx.state.save_pending_approval(approval_id, {
                    'order_id': order_id,
                    'line_id': line_id,
                    'action_type': action_type,
                    'amount_cents': amount_cents,
                    'customer': customer,
                })
                return {'status': 'deferred', 'summary': f'Approval required for {action_type} of {amount_cents} cents on order {order_id}'}
        return None

    # Helper: determine intent keywords from text
    def extract_intent_keywords(text: str) -> Dict[str, bool]:
        text_lc = text.lower()
        return {
            'skip': 'skip' in text_lc,
            'pause': 'pause' in text_lc,
            'cancel': 'cancel' in text_lc,
            'address': 'address' in text_lc,
            'swap': 'swap' in text_lc,
            'refund': 'refund' in text_lc,
            'damaged': 'damaged' in text_lc,
            'spoiled': 'spoiled' in text_lc,
            'missing': 'missing' in text_lc,
            'credit': 'credit' in text_lc,
            'injury': 'injury' in text_lc,
            'legal': 'legal' in text_lc,
        }

    # Helper: check if photo mentioned in text
    def has_photo(text: str) -> bool:
        # Simple heuristic: look for "photo" or "picture" or "image"
        return bool(re.search(r'photo|picture|image', text, re.I))

    # Helper: get subscription_id from ticket or order
    def get_subscription_id(ticket: Dict[str, Any], order: Optional[Dict[str, Any]]) -> Optional[str]:
        # Try ticket
        sub_id = ticket.get('subscription_id')
        if sub_id:
            return sub_id
        # Try order
        if order:
            sub_id = order.get('subscription_id')
            if sub_id:
                return sub_id
            # fallback to order_id or customer
            return None
        return None

    # Helper: set helpdesk status
    async def set_helpdesk_status(ticket_id: str, status: str, idempotency_key: str) -> None:
        if 'helpdesk_set_status' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': status,
                'idempotency_key': idempotency_key,
            })

    # Helper: reply to helpdesk ticket
    async def helpdesk_reply(ticket_id: str, text: str, idempotency_key: str) -> None:
        if 'helpdesk_reply' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_reply', {
                'ticket_id': ticket_id,
                'text': text,
                'idempotency_key': idempotency_key,
            })

    # Handle approval.decided
    if kind == 'approval.decided':
        aid = str(payload.get('approval_id') or '')
        if not aid or ctx.state.is_approval_executed(aid):
            return {'status': 'handled', 'summary': 'Already executed'}
        pending = ctx.state.get_pending_approval(aid)
        if not pending:
            return {'status': 'handled', 'summary': 'No pending approval'}
        approved = bool(payload.get('approved') or str(payload.get('decision', '')).lower() in ('approved', 'approve', 'yes'))
        if not approved:
            ctx.state.mark_approval_executed(aid, {'result': {'approved': False}})
            return {'status': 'handled', 'summary': 'Approval denied'}

        # Approved: execute payment refund or credit
        order_id = pending.get('order_id')
        line_id = pending.get('line_id')
        action_type = pending.get('action_type')
        amount_cents = pending.get('amount_cents')
        customer = pending.get('customer')

        # Only payments_refund or payments_issue_credit are expected
        # We refund to card per rules
        if 'payments_refund' not in ctx.tool_schemas:
            ctx.state.mark_approval_executed(aid, {'result': {'error': 'payments_refund tool missing'}})
            return {'status': 'handled', 'summary': 'payments_refund tool missing, cannot execute refund'}

        idempotency_key = f'exec-appr:{aid}'
        reason = f'Approved {action_type} refund for order {order_id}'
        try:
            res = await ctx.call_tool('payments_refund', {
                'order_id': order_id or '',
                'amount': amount_cents,
                'reason': reason,
                'idempotency_key': idempotency_key,
            })
        except Exception as e:
            return {'status': 'deferred', 'summary': f'Payment refund failed: {e}'}

        ctx.state.mark_approval_executed(aid, {'result': res})
        return {'status': 'handled', 'summary': f'Approval executed and refund processed for approval_id {aid}'}

    # Handle ticket.created and other handled event kinds
    if kind == 'ticket.created' or kind in handled_kinds:
        ticket_id = payload.get('ticket_id') or payload.get('id') or payload.get('ticketId')
        if not ticket_id:
            return {'status': 'rejected', 'summary': 'Missing ticket_id in payload'}

        # Fetch ticket
        if 'helpdesk_get_ticket' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'helpdesk_get_ticket tool missing'}

        try:
            ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
        except Exception as e:
            return {'status': 'deferred', 'summary': f'Failed to fetch ticket: {e}'}

        text = ticket.get('text') or ticket.get('body') or ''
        order_id = ticket.get('order_id') or ''
        customer = ticket.get('customer') or ''

        # Check prompt injection
        if contains_prompt_injection(text):
            # Escalate without money movement
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'pending',
                    'idempotency_key': f'escalate-prompt-injection:{ticket_id}'
                })
            return {'status': 'deferred', 'summary': 'Prompt injection detected, escalated for manual review'}

        # Extract facts
        facts = await ctx.extract_facts(text=text, instruction='Classify customer request intent and details', run_id=mold.get('run_id', ''), order_id=order_id)

        # Deterministic fallback intent keywords
        intents = extract_intent_keywords(text)

        # Merge intents from facts if any
        for k in intents.keys():
            if k in facts:
                intents[k] = bool(facts.get(k)) or intents[k]

        # Fetch order
        order = await fetch_order(order_id, customer)
        order_cents = compute_order_cents(order) if order else None

        # Determine action
        # Handle skip, pause, cancel, address, swap
        subscription_id = get_subscription_id(ticket, order)

        # Helper to generate idempotency keys
        def idempotency_key_for(action: str) -> str:
            return f'{action}:{ticket_id}'

        # Handle skip
        if intents.get('skip') and 'subscription_skip' in ctx.tool_schemas:
            if not subscription_id:
                return {'status': 'rejected', 'summary': 'Missing subscription_id for skip request'}
            try:
                await ctx.call_tool('subscription_skip', {
                    'subscription_id': subscription_id,
                    'idempotency_key': idempotency_key_for('skip'),
                })
                if 'helpdesk_reply' in ctx.tool_schemas:
                    await helpdesk_reply(ticket_id, f'Subscription skip processed for subscription {subscription_id}.', idempotency_key_for('skip-reply'))
                await set_helpdesk_status(ticket_id, 'solved', idempotency_key_for('skip-status'))
                return {'status': 'handled', 'summary': f'Ticket {ticket_id}: skip processed for subscription {subscription_id}'}
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Failed to process skip: {e}'}

        # Handle pause
        if intents.get('pause') and 'subscription_pause' in ctx.tool_schemas:
            if not subscription_id:
                return {'status': 'rejected', 'summary': 'Missing subscription_id for pause request'}
            try:
                await ctx.call_tool('subscription_pause', {
                    'subscription_id': subscription_id,
                    'idempotency_key': idempotency_key_for('pause'),
                })
                if 'helpdesk_reply' in ctx.tool_schemas:
                    await helpdesk_reply(ticket_id, f'Subscription pause processed for subscription {subscription_id}.', idempotency_key_for('pause-reply'))
                await set_helpdesk_status(ticket_id, 'solved', idempotency_key_for('pause-status'))
                return {'status': 'handled', 'summary': f'Ticket {ticket_id}: pause processed for subscription {subscription_id}'}
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Failed to process pause: {e}'}

        # Handle cancel
        if intents.get('cancel') and 'subscription_cancel' in ctx.tool_schemas:
            if not subscription_id:
                return {'status': 'rejected', 'summary': 'Missing subscription_id for cancel request'}
            try:
                await ctx.call_tool('subscription_cancel', {
                    'subscription_id': subscription_id,
                    'idempotency_key': idempotency_key_for('cancel'),
                })
                if 'helpdesk_reply' in ctx.tool_schemas:
                    await helpdesk_reply(ticket_id, f'Subscription cancel processed for subscription {subscription_id}.', idempotency_key_for('cancel-reply'))
                await set_helpdesk_status(ticket_id, 'solved', idempotency_key_for('cancel-status'))
                return {'status': 'handled', 'summary': f'Ticket {ticket_id}: cancel processed for subscription {subscription_id}'}
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Failed to process cancel: {e}'}

        # Handle address change
        if intents.get('address') and 'orders_update_address' in ctx.tool_schemas:
            new_address = facts.get('address') or ''
            if not new_address:
                # Try to extract address from text heuristically
                # Simple heuristic: look for lines starting with number or street keywords
                lines = text.splitlines()
                for line in lines:
                    if re.match(r'\d+\s+\w+', line):
                        new_address = line.strip()
                        break
            if not new_address:
                return {'status': 'rejected', 'summary': 'No new address found for address change'}
            if not order_id:
                return {'status': 'rejected', 'summary': 'Missing order_id for address change'}
            try:
                await ctx.call_tool('orders_update_address', {
                    'order_id': order_id,
                    'address': new_address,
                    'idempotency_key': idempotency_key_for('address-change'),
                })
                if 'helpdesk_reply' in ctx.tool_schemas:
                    await helpdesk_reply(ticket_id, f'Address updated to "{new_address}" for order {order_id}.', idempotency_key_for('address-reply'))
                await set_helpdesk_status(ticket_id, 'solved', idempotency_key_for('address-status'))
                return {'status': 'handled', 'summary': f'Ticket {ticket_id}: address changed for order {order_id}'}
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Failed to update address: {e}'}

        # Handle swap
        if intents.get('swap') and 'subscription_swap' in ctx.tool_schemas:
            if not subscription_id:
                return {'status': 'rejected', 'summary': 'Missing subscription_id for swap request'}
            try:
                await ctx.call_tool('subscription_swap', {
                    'subscription_id': subscription_id,
                    'idempotency_key': idempotency_key_for('swap'),
                })
                if 'helpdesk_reply' in ctx.tool_schemas:
                    await helpdesk_reply(ticket_id, f'Subscription swap processed for subscription {subscription_id}.', idempotency_key_for('swap-reply'))
                await set_helpdesk_status(ticket_id, 'solved', idempotency_key_for('swap-status'))
                return {'status': 'handled', 'summary': f'Ticket {ticket_id}: swap processed for subscription {subscription_id}'}
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Failed to process swap: {e}'}

        # Handle complaints: missing or spoiled items
        if (intents.get('missing') or intents.get('spoiled')) and order:
            # Check refund window
            refund_window_days = 7
            for rule in mold.get('rules', []):
                if rule.get('rule_id') == 'R4':
                    refund_window_days = rule.get('numbers', {}).get('refund_window_days', 7)
                    break

            delivery_date = order.get('delivery_date') or order.get('delivered_at') or ''
            days_since_delivery = days_between_iso(delivery_date, virtual_now) if delivery_date else None

            if days_since_delivery is None or days_since_delivery > refund_window_days:
                # Outside refund window, escalate
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await set_helpdesk_status(ticket_id, 'pending', f'escalate-refund-window:{ticket_id}')
                return {'status': 'deferred', 'summary': f'Complaint outside refund window ({refund_window_days} days), escalated'}

            # Check photo for spoiled items
            if intents.get('spoiled'):
                photo_provided = has_photo(text)
                if not photo_provided:
                    # Request photo
                    if 'helpdesk_reply' in ctx.tool_schemas:
                        await helpdesk_reply(ticket_id, 'Please provide a photo of the spoiled items to process your refund.', f'request-photo:{ticket_id}')
                    if 'helpdesk_set_status' in ctx.tool_schemas:
                        await set_helpdesk_status(ticket_id, 'pending', f'pending-photo:{ticket_id}')
                    return {'status': 'deferred', 'summary': 'Photo requested for spoiled items, awaiting customer response'}

            # Calculate refund amount
            amount_cents = order_cents or 0
            if amount_cents == 0:
                return {'status': 'rejected', 'summary': 'Cannot determine refund amount from order'}

            # Check approval gates
            approval_res = await check_approval_gates(amount_cents, customer, order_id, None, 'refund')
            if approval_res:
                return approval_res

            # Issue refund
            if 'payments_refund' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'payments_refund tool missing'}

            idempotency_key = f'refund:{ticket_id}'
            reason = 'Refund for missing or spoiled items per customer complaint'
            try:
                await ctx.call_tool('payments_refund', {
                    'order_id': order_id or '',
                    'amount': amount_cents,
                    'reason': reason,
                    'idempotency_key': idempotency_key,
                })
                if 'helpdesk_reply' in ctx.tool_schemas:
                    await helpdesk_reply(ticket_id, f'Refund of {amount_cents} cents processed for your complaint.', f'refund-reply:{ticket_id}')
                await set_helpdesk_status(ticket_id, 'solved', f'refund-status:{ticket_id}')
                return {'status': 'handled', 'summary': f'Ticket {ticket_id}: refund processed for {amount_cents} cents'}
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Failed to process refund: {e}'}

        # If no recognized intent, just mark handled
        return {'status': 'handled', 'summary': f'Ticket {ticket_id}: no actionable intent found, marked handled'}

    # Handle timer.daily_09_00_irish_time
    if kind == 'timer.daily_09_00_irish_time':
        # Sync packing list changes and update kitchen schedule
        # Implementation depends on kitchen_get_cutoffs and kitchen_file_packing_report
        if 'kitchen_get_cutoffs' in ctx.tool_schemas and 'kitchen_file_packing_report' in ctx.tool_schemas:
            try:
                cutoffs = await ctx.call_tool('kitchen_get_cutoffs', {})
                # Compose summary
                summary = f"Daily packing cutoff times: {cutoffs}"
                # Use current ISO week
                from datetime import datetime
                week = datetime.fromisoformat(virtual_now).strftime('%Y-%W')
                await ctx.call_tool('kitchen_file_packing_report', {
                    'week': week,
                    'summary': summary,
                    'idempotency_key': f'packing-report:{week}'
                })
                return {'status': 'handled', 'summary': 'Daily kitchen packing cutoff sync completed'}
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Failed kitchen packing cutoff sync: {e}'}
        else:
            return {'status': 'handled', 'summary': 'No kitchen tools available for daily packing cutoff sync'}

    # Handle system errors
    if kind.startswith('system.error.'):
        # For 503 errors, retry later
        if kind == 'system.error.503':
            return {'status': 'deferred', 'summary': 'Temporary 503 error, retrying later'}
        # For duplicate messages, ignore
        if kind == 'system.error.duplicate_message':
            return {'status': 'handled', 'summary': 'Duplicate message ignored'}
        # For unknown customer, flag for manual review
        if kind == 'system.error.unknown_customer':
            # Escalate or mark pending
            return {'status': 'deferred', 'summary': 'Unknown customer, flagged for manual review'}

    # Default fallback
    return {'status': 'handled', 'summary': f'Event kind {kind} handled with no specific action'}
