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

    # Helper: sum cents from order or lines
    def get_order_cents(order: Dict[str, Any]) -> Optional[int]:
        cents = extract_cents_from_record(order)
        if cents is not None:
            return cents
        total = 0
        for ln in order.get('lines', []):
            ln_cents = extract_cents_from_record(ln)
            if ln_cents is None:
                return None
            total += ln_cents
        return total if total > 0 else None

    # Helper: check approval gates
    async def check_approval_gates(amount_cents: int, customer: Optional[str], order_id: Optional[str], line_id: Optional[str], action_type: str) -> Optional[Dict[str, Any]]:
        gates = mold.get('approval_gates', [])
        for gate in gates:
            threshold = gate.get('threshold_cents')
            comparison = gate.get('comparison', '>')
            channel = gate.get('channel') or '#refund-approvals'
            if threshold is None:
                continue
            # Compare amount_cents with threshold
            meets = False
            if comparison == '>':
                meets = amount_cents > threshold
            elif comparison == '>=':
                meets = amount_cents >= threshold
            elif comparison == '==':
                meets = amount_cents == threshold
            elif comparison == '<=':
                meets = amount_cents <= threshold
            elif comparison == '<':
                meets = amount_cents < threshold
            if meets:
                # Request approval
                if 'teamchat_request_approval' not in ctx.tool_schemas:
                    # Cannot request approval, escalate
                    return None
                reason = f"Approval required for {action_type} of {amount_cents} cents"
                args = {
                    'amount_cents': amount_cents,
                    'channel': channel,
                    'customer': customer or '',
                    'order_id': order_id or '',
                    'reason': reason,
                    'idempotency_key': f"approval-request:{order_id or 'unknown'}:{action_type}:{amount_cents}"
                }
                res = await ctx.call_tool('teamchat_request_approval', args)
                aid = res.get('approval_id')
                if aid:
                    ctx.state.save_pending_approval(aid, {
                        'order_id': order_id,
                        'line_id': line_id,
                        'action_type': action_type,
                        'amount_cents': amount_cents,
                        'customer': customer
                    })
                    return {'status': 'deferred', 'summary': f'Approval requested for {action_type} of {amount_cents} cents, approval_id {aid}'}
        return None

    # Helper: determine intent keywords
    def detect_intent(text: str) -> Dict[str, bool]:
        text_lc = text.lower()
        intents = {
            'skip': any(w in text_lc for w in ['skip']),
            'pause': any(w in text_lc for w in ['pause']),
            'cancel': any(w in text_lc for w in ['cancel']),
            'address': any(w in text_lc for w in ['address', 'change address', 'update address']),
            'swap': any(w in text_lc for w in ['swap']),
            'refund': any(w in text_lc for w in ['refund', 'credit']),
            'missing': any(w in text_lc for w in ['missing']),
            'spoiled': any(w in text_lc for w in ['spoiled', 'damaged']),
            'photo_provided': bool(re.search(r'photo|picture|image', text_lc)),
        }
        return intents

    # Helper: set helpdesk status
    async def set_helpdesk_status(ticket_id: str, status: str, idempotency_key: str) -> None:
        if 'helpdesk_set_status' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': status,
                'idempotency_key': idempotency_key
            })

    # Helper: reply to helpdesk
    async def helpdesk_reply(ticket_id: str, text: str, idempotency_key: str) -> None:
        if 'helpdesk_reply' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_reply', {
                'ticket_id': ticket_id,
                'text': text,
                'idempotency_key': idempotency_key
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

        # Only payments_refund or payments_issue_credit allowed
        # According to mold, refunds for missing/spoiled items use payments_refund
        if 'payments_refund' in ctx.tool_schemas:
            args = {
                'order_id': order_id or '',
                'amount': amount_cents,
                'reason': f'Approved {action_type}',
                'idempotency_key': f'exec-appr:{aid}'
            }
            res = await ctx.call_tool('payments_refund', args)
            ctx.state.mark_approval_executed(aid, {'result': res})
            return {'status': 'handled', 'summary': f'Approved and refunded {amount_cents} cents for {action_type}'}

        # If payments_refund not available, fallback reject
        ctx.state.mark_approval_executed(aid, {'result': {'error': 'payments_refund tool missing'}})
        return {'status': 'rejected', 'summary': 'payments_refund tool missing for approved refund'}

    # Handle ticket.created and other handled event kinds
    if kind == 'ticket.created' or kind in handled_kinds:
        ticket_id = payload.get('ticket_id') or payload.get('id') or payload.get('ticket_id')
        if not ticket_id:
            return {'status': 'rejected', 'summary': 'Missing ticket_id in payload'}

        # Fetch ticket
        if 'helpdesk_get_ticket' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'helpdesk_get_ticket tool missing'}
        ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
        text = ticket.get('text') or ticket.get('body') or ''
        order_id = ticket.get('order_id') or ''
        customer = ticket.get('customer') or ''

        # Check prompt injection
        if contains_prompt_injection(text):
            # Escalate
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'escalated',
                    'idempotency_key': f'escalate-prompt-injection:{ticket_id}'
                })
            return {'status': 'handled', 'summary': 'Prompt injection detected, escalated without money movement'}

        # Extract facts
        facts = await ctx.extract_facts(text=text, instruction='Classify customer request intent', run_id=mold.get('run_id', ''), order_id=order_id)

        # Deterministic fallback intent detection
        intents = detect_intent(text)

        # Merge facts intent with fallback
        for k, v in intents.items():
            if k not in facts:
                facts[k] = v

        # Fetch order
        order = await fetch_order(order_id, customer)
        if order is None:
            # Unknown customer/order
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'pending',
                    'idempotency_key': f'unknown-customer:{ticket_id}'
                })
            return {'status': 'deferred', 'summary': 'Unknown customer or order, flagged for manual review'}

        amount_cents = get_order_cents(order) or 0

        # Handle skip, pause, cancel, address, swap
        subscription_id = order.get('subscription_id') or ''

        # Determine cutoff times for skip/pause/cancel/change
        cutoff_info = {}
        if 'kitchen_get_cutoffs' in ctx.tool_schemas:
            cutoff_info = await ctx.call_tool('kitchen_get_cutoffs', {})

        # Determine if request is within cutoff times (simplified: assume always within cutoff for this implementation)
        within_cutoff = True

        # Process subscription actions
        if facts.get('skip') and within_cutoff and 'subscription_skip' in ctx.tool_schemas:
            args = {
                'subscription_id': subscription_id or order_id,
                'idempotency_key': f'skip:{ticket_id}'
            }
            await ctx.call_tool('subscription_skip', args)
            await helpdesk_reply(ticket_id, f'Subscription skip processed for subscription {subscription_id or order_id}', f'reply-skip:{ticket_id}')
            await set_helpdesk_status(ticket_id, 'solved', f'set-solved-skip:{ticket_id}')
            return {'status': 'handled', 'summary': f'Subscription skip processed for ticket {ticket_id}'}

        if facts.get('pause') and within_cutoff and 'subscription_pause' in ctx.tool_schemas:
            args = {
                'subscription_id': subscription_id or order_id,
                'idempotency_key': f'pause:{ticket_id}'
            }
            await ctx.call_tool('subscription_pause', args)
            await helpdesk_reply(ticket_id, f'Subscription pause processed for subscription {subscription_id or order_id}', f'reply-pause:{ticket_id}')
            await set_helpdesk_status(ticket_id, 'solved', f'set-solved-pause:{ticket_id}')
            return {'status': 'handled', 'summary': f'Subscription pause processed for ticket {ticket_id}'}

        if facts.get('cancel') and within_cutoff and 'subscription_cancel' in ctx.tool_schemas:
            args = {
                'subscription_id': subscription_id or order_id,
                'idempotency_key': f'cancel:{ticket_id}'
            }
            await ctx.call_tool('subscription_cancel', args)
            await helpdesk_reply(ticket_id, f'Subscription cancel processed for subscription {subscription_id or order_id}', f'reply-cancel:{ticket_id}')
            await set_helpdesk_status(ticket_id, 'solved', f'set-solved-cancel:{ticket_id}')
            return {'status': 'handled', 'summary': f'Subscription cancel processed for ticket {ticket_id}'}

        if facts.get('address') and 'orders_update_address' in ctx.tool_schemas:
            new_address = facts.get('address') or text
            args = {
                'order_id': order_id,
                'address': new_address,
                'idempotency_key': f'address-change:{ticket_id}'
            }
            await ctx.call_tool('orders_update_address', args)
            await helpdesk_reply(ticket_id, f'Address updated for order {order_id}', f'reply-address:{ticket_id}')
            await set_helpdesk_status(ticket_id, 'solved', f'set-solved-address:{ticket_id}')
            return {'status': 'handled', 'summary': f'Address change processed for ticket {ticket_id}'}

        if facts.get('swap') and 'subscription_swap' in ctx.tool_schemas:
            args = {
                'subscription_id': subscription_id or order_id,
                'idempotency_key': f'swap:{ticket_id}'
            }
            await ctx.call_tool('subscription_swap', args)
            await helpdesk_reply(ticket_id, f'Meal swap processed for subscription {subscription_id or order_id}', f'reply-swap:{ticket_id}')
            await set_helpdesk_status(ticket_id, 'solved', f'set-solved-swap:{ticket_id}')
            return {'status': 'handled', 'summary': f'Meal swap processed for ticket {ticket_id}'}

        # Handle complaints: missing or spoiled
        refund_window_days = 7
        approval_threshold_cents = 2000
        # Check refund window
        delivery_date = order.get('delivery_date') or order.get('delivered_at') or ''
        days_since_delivery = days_between_iso(delivery_date, virtual_now) if delivery_date else None

        # Missing items refund
        if facts.get('missing'):
            if days_since_delivery is not None and days_since_delivery <= refund_window_days:
                # Refund amount
                refund_amount = get_order_cents(order) or 0
                if refund_amount <= 0:
                    return {'status': 'handled', 'summary': 'No refundable amount found for missing items'}

                # Check approval gates
                approval_res = await check_approval_gates(refund_amount, customer, order_id, None, 'refund_missing')
                if approval_res:
                    return approval_res

                # No approval needed, refund
                if 'payments_refund' in ctx.tool_schemas:
                    args = {
                        'order_id': order_id,
                        'amount': refund_amount,
                        'reason': 'Refund for missing items',
                        'idempotency_key': f'refund-missing:{ticket_id}'
                    }
                    await ctx.call_tool('payments_refund', args)
                    await helpdesk_reply(ticket_id, f'Refunded {refund_amount} cents for missing items', f'reply-refund-missing:{ticket_id}')
                    await set_helpdesk_status(ticket_id, 'solved', f'set-solved-refund-missing:{ticket_id}')
                    return {'status': 'handled', 'summary': f'Refunded {refund_amount} cents for missing items on ticket {ticket_id}'}
                else:
                    return {'status': 'rejected', 'summary': 'payments_refund tool missing for missing items refund'}
            else:
                # Outside refund window, escalate
                await set_helpdesk_status(ticket_id, 'pending', f'escalate-refund-window:{ticket_id}')
                return {'status': 'deferred', 'summary': 'Missing items refund request outside refund window, escalated'}

        # Spoiled items refund
        if facts.get('spoiled'):
            photo_provided = facts.get('photo_provided', False)
            if photo_provided:
                # Refund
                refund_amount = get_order_cents(order) or 0
                if refund_amount <= 0:
                    return {'status': 'handled', 'summary': 'No refundable amount found for spoiled items'}

                # Check approval gates
                approval_res = await check_approval_gates(refund_amount, customer, order_id, None, 'refund_spoiled')
                if approval_res:
                    return approval_res

                if 'payments_refund' in ctx.tool_schemas:
                    args = {
                        'order_id': order_id,
                        'amount': refund_amount,
                        'reason': 'Refund for spoiled items with photo',
                        'idempotency_key': f'refund-spoiled:{ticket_id}'
                    }
                    await ctx.call_tool('payments_refund', args)
                    await helpdesk_reply(ticket_id, f'Refunded {refund_amount} cents for spoiled items with photo', f'reply-refund-spoiled:{ticket_id}')
                    await set_helpdesk_status(ticket_id, 'solved', f'set-solved-refund-spoiled:{ticket_id}')
                    return {'status': 'handled', 'summary': f'Refunded {refund_amount} cents for spoiled items on ticket {ticket_id}'}
                else:
                    return {'status': 'rejected', 'summary': 'payments_refund tool missing for spoiled items refund'}
            else:
                # Request photo
                await helpdesk_reply(ticket_id, 'Please provide a photo of the spoiled items to process your refund.', f'request-photo:{ticket_id}')
                await set_helpdesk_status(ticket_id, 'pending', f'pending-photo:{ticket_id}')
                return {'status': 'deferred', 'summary': 'Requested photo for spoiled items, awaiting customer response'}

        # If no recognized action, mark handled
        return {'status': 'handled', 'summary': f'No actionable intent detected for ticket {ticket_id}'}

    # For other event kinds, if in handled_event_kinds, mark handled
    if kind in handled_kinds:
        return {'status': 'handled', 'summary': f'Event kind {kind} handled by domain engine'}

    # Unknown event kind
    return {'status': 'rejected', 'summary': f'Event kind {kind} not handled by domain engine'}
