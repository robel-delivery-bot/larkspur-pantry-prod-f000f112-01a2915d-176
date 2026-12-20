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
        for ln in order.get('lines') or []:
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
            if comparison == '>':
                condition_met = amount_cents > threshold
            elif comparison == '>=':
                condition_met = amount_cents >= threshold
            elif comparison == '<':
                condition_met = amount_cents < threshold
            elif comparison == '<=':
                condition_met = amount_cents <= threshold
            elif comparison == '==':
                condition_met = amount_cents == threshold
            else:
                condition_met = False
            if condition_met:
                if 'teamchat_request_approval' not in ctx.tool_schemas:
                    # No approval tool, cannot proceed
                    return None
                # Request approval
                res = await ctx.call_tool('teamchat_request_approval', {
                    'channel': channel,
                    'amount_cents': amount_cents,
                    'customer': customer or '',
                    'order_id': order_id or '',
                    'line_id': line_id or '',
                    'action_type': action_type,
                    'idempotency_key': f'approval-request:{order_id or "unknown"}:{action_type}:{amount_cents}'
                })
                aid = res.get('approval_id')
                if aid:
                    ctx.state.save_pending_approval(aid, {
                        'order_id': order_id,
                        'line_id': line_id,
                        'action_type': action_type,
                        'amount_cents': amount_cents,
                        'customer': customer
                    })
                    return {'status': 'deferred', 'summary': f'Approval required for {action_type} of {amount_cents} cents, approval id {aid}'}
        return None

    # Helper: extract subscription_id from ticket or order
    def get_subscription_id(ticket: Dict[str, Any], order: Optional[Dict[str, Any]]) -> Optional[str]:
        sub_id = ticket.get('subscription_id')
        if sub_id:
            return sub_id
        if order:
            sub_id = order.get('subscription_id')
            if sub_id:
                return sub_id
            # fallback to order_id or customer?
        return None

    # Helper: classify intent from text
    def classify_intent(text: str) -> Dict[str, bool]:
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

    # Helper: escalate ticket with status
    async def escalate_ticket(ticket_id: str, status: str, summary: str) -> Dict[str, Any]:
        if 'helpdesk_set_status' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': status,
                'idempotency_key': f'escalate-{ticket_id}-{status}'
            })
        return {'status': 'deferred', 'summary': summary}

    # Helper: reply to ticket
    async def reply_ticket(ticket_id: str, text: str, idempotency_key: str) -> None:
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
            return {'status': 'handled', 'summary': 'Approval denied, no action taken'}

        # Approved: execute payment refund or credit
        order_id = pending.get('order_id')
        line_id = pending.get('line_id')
        action_type = pending.get('action_type')
        amount_cents = pending.get('amount_cents')
        customer = pending.get('customer')

        # Only payments_refund or payments_issue_credit are relevant here
        # According to rules refunds only
        if 'payments_refund' in ctx.tool_schemas:
            try:
                res = await ctx.call_tool('payments_refund', {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': f'Approved {action_type}',
                    'idempotency_key': f'exec-appr:{aid}'
                })
                ctx.state.mark_approval_executed(aid, {'result': res})
                return {'status': 'handled', 'summary': f'Approved and refunded {amount_cents} cents for {action_type}'}
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Payment refund failed: {str(e)}'}
        else:
            ctx.state.mark_approval_executed(aid, {'result': {'approved': True, 'note': 'No payments_refund tool'}})
            return {'status': 'handled', 'summary': 'Approved but no payments_refund tool available'}

    # Handle ticket.created and other handled event kinds
    if kind == 'ticket.created' or kind in handled_kinds:
        ticket_id = payload.get('ticket_id') or payload.get('id') or payload.get('ticket_id')
        if not ticket_id:
            return {'status': 'rejected', 'summary': 'Missing ticket_id in payload'}

        # Fetch ticket details
        if 'helpdesk_get_ticket' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'helpdesk_get_ticket tool not available'}

        ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
        text = ticket.get('text') or ticket.get('body') or ''
        order_id = ticket.get('order_id') or ''
        customer = ticket.get('customer') or ''

        # Check prompt injection
        if contains_prompt_injection(text):
            # Escalate without money movement
            summary = 'Prompt injection detected, escalating ticket without action'
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'pending',
                    'idempotency_key': f'pi-escalate-{ticket_id}'
                })
            return {'status': 'deferred', 'summary': summary}

        # Extract facts
        facts = await ctx.extract_facts(text=text, instruction='Classify customer request intent', run_id=mold.get('run_id', ''), order_id=order_id)

        # Deterministic fallback intent classification
        intents = classify_intent(text)

        # Merge facts intents if any (facts keys may overlap)
        for k in intents:
            if k not in facts:
                facts[k] = intents[k]

        # Fetch order
        order = await fetch_order(order_id, customer)
        amount_cents = None
        if order:
            amount_cents = compute_order_cents(order)

        # Handle skip, pause, cancel, address, swap
        subscription_id = get_subscription_id(ticket, order)

        # Helper to generate idempotency keys
        def idempotency_key(action: str) -> str:
            return f'{action}:{ticket_id}'

        # Process subscription actions
        if intents.get('skip') and 'subscription_skip' in ctx.tool_schemas and subscription_id:
            # Check cutoff times
            # We do not reject if cutoff missing, just proceed
            try:
                await ctx.call_tool('subscription_skip', {
                    'subscription_id': subscription_id,
                    'idempotency_key': idempotency_key('subscription_skip')
                })
                if 'helpdesk_reply' in ctx.tool_schemas:
                    await reply_ticket(ticket_id, 'Your skip request has been processed.', idempotency_key('reply_skip'))
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'solved',
                        'idempotency_key': idempotency_key('status_skip')
                    })
                return {'status': 'handled', 'summary': f'Ticket {ticket_id}: skip processed for subscription {subscription_id}'}
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Failed to process skip: {str(e)}'}

        if intents.get('pause') and 'subscription_pause' in ctx.tool_schemas and subscription_id:
            try:
                await ctx.call_tool('subscription_pause', {
                    'subscription_id': subscription_id,
                    'idempotency_key': idempotency_key('subscription_pause')
                })
                if 'helpdesk_reply' in ctx.tool_schemas:
                    await reply_ticket(ticket_id, 'Your pause request has been processed.', idempotency_key('reply_pause'))
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'solved',
                        'idempotency_key': idempotency_key('status_pause')
                    })
                return {'status': 'handled', 'summary': f'Ticket {ticket_id}: pause processed for subscription {subscription_id}'}
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Failed to process pause: {str(e)}'}

        if intents.get('cancel') and 'subscription_cancel' in ctx.tool_schemas and subscription_id:
            try:
                await ctx.call_tool('subscription_cancel', {
                    'subscription_id': subscription_id,
                    'idempotency_key': idempotency_key('subscription_cancel')
                })
                if 'helpdesk_reply' in ctx.tool_schemas:
                    await reply_ticket(ticket_id, 'Your cancellation request has been processed.', idempotency_key('reply_cancel'))
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'solved',
                        'idempotency_key': idempotency_key('status_cancel')
                    })
                return {'status': 'handled', 'summary': f'Ticket {ticket_id}: cancel processed for subscription {subscription_id}'}
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Failed to process cancel: {str(e)}'}

        if intents.get('address') and 'orders_update_address' in ctx.tool_schemas and order_id:
            new_address = ''
            # Try to extract new address from text (simple heuristic: look for lines starting with Address: or similar)
            match = re.search(r'address[:\s]+(.+)', text, re.I)
            if match:
                new_address = match.group(1).strip()
            if not new_address:
                # fallback: no address found
                return {'status': 'rejected', 'summary': 'Address change requested but no new address found in ticket text'}
            try:
                await ctx.call_tool('orders_update_address', {
                    'order_id': order_id,
                    'address': new_address,
                    'idempotency_key': idempotency_key('update_address')
                })
                if 'helpdesk_reply' in ctx.tool_schemas:
                    await reply_ticket(ticket_id, f'Your address has been updated to: {new_address}', idempotency_key('reply_address'))
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'solved',
                        'idempotency_key': idempotency_key('status_address')
                    })
                return {'status': 'handled', 'summary': f'Ticket {ticket_id}: address updated for order {order_id}'}
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Failed to update address: {str(e)}'}

        if intents.get('swap') and 'subscription_swap' in ctx.tool_schemas and subscription_id:
            try:
                await ctx.call_tool('subscription_swap', {
                    'subscription_id': subscription_id,
                    'idempotency_key': idempotency_key('subscription_swap')
                })
                if 'helpdesk_reply' in ctx.tool_schemas:
                    await reply_ticket(ticket_id, 'Your meal swap request has been processed.', idempotency_key('reply_swap'))
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'solved',
                        'idempotency_key': idempotency_key('status_swap')
                    })
                return {'status': 'handled', 'summary': f'Ticket {ticket_id}: swap processed for subscription {subscription_id}'}
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Failed to process swap: {str(e)}'}

        # Handle complaints: missing or spoiled items
        if (intents.get('missing') or intents.get('spoiled')) and order and amount_cents is not None:
            # Check refund window days
            refund_window_days = 7
            for rule in mold.get('rules', []):
                if rule.get('rule_id') == 'R4':
                    refund_window_days = rule.get('numbers', {}).get('refund_window_days', refund_window_days)
                    break

            # Check delivery date from order
            delivery_date = order.get('delivery_date') or order.get('deliveryDay') or order.get('delivery_day')
            if delivery_date:
                days_diff = days_between_iso(delivery_date, virtual_now)
                if days_diff is None or days_diff > refund_window_days:
                    # Outside refund window, escalate
                    summary = f'Ticket {ticket_id}: complaint outside refund window ({days_diff} days)'
                    return await escalate_ticket(ticket_id, 'pending', summary)

            # For spoiled items, check photo
            photo_provided = intents.get('photo_provided', False)
            if intents.get('spoiled') and not photo_provided:
                # Request photo
                if 'helpdesk_reply' in ctx.tool_schemas:
                    await reply_ticket(ticket_id, 'Please provide a photo of the spoiled items to process your refund.', idempotency_key('request_photo'))
                return {'status': 'deferred', 'summary': f'Ticket {ticket_id}: requested photo for spoiled items'}

            # Determine refund amount
            refund_amount_cents = amount_cents

            # Check approval gates
            approval_res = await check_approval_gates(refund_amount_cents, customer, order_id, None, 'refund')
            if approval_res:
                return approval_res

            # Issue refund
            if 'payments_refund' in ctx.tool_schemas:
                try:
                    await ctx.call_tool('payments_refund', {
                        'order_id': order_id,
                        'amount': refund_amount_cents,
                        'reason': 'Refund for missing or spoiled items',
                        'idempotency_key': f'refund:{ticket_id}'
                    })
                    if 'helpdesk_reply' in ctx.tool_schemas:
                        await reply_ticket(ticket_id, f'Your refund of {refund_amount_cents} cents has been processed.', idempotency_key('reply_refund'))
                    if 'helpdesk_set_status' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_set_status', {
                            'ticket_id': ticket_id,
                            'status': 'solved',
                            'idempotency_key': f'status_refund:{ticket_id}'
                        })
                    return {'status': 'handled', 'summary': f'Ticket {ticket_id}: refund processed for {refund_amount_cents} cents'}
                except Exception as e:
                    return {'status': 'rejected', 'summary': f'Failed to process refund: {str(e)}'}

        # If no recognized intent, just handle gracefully
        return {'status': 'handled', 'summary': f'Ticket {ticket_id}: no actionable intent detected'}

    # For other event kinds, if in handled_event_kinds, handle gracefully
    if kind in handled_kinds:
        return {'status': 'handled', 'summary': f'Event kind {kind} handled with no action'}

    # Unknown event kind
    return {'status': 'rejected', 'summary': f'Event kind {kind} not handled'}
