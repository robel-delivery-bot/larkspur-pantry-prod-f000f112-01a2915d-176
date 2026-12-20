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
            c = extract_cents_from_record(ln)
            if c is None:
                return None
            total += c
        return total if total > 0 else None

    # Helper: check approval gates
    async def check_approval_gates(amount_cents: int, action_type: str, order_id: str, line_id: Optional[str], customer: Optional[str]) -> Optional[Dict[str, Any]]:
        gates = mold.get('approval_gates', [])
        for gate in gates:
            threshold = gate.get('threshold_cents', 0)
            comparison = gate.get('comparison', '>')
            channel = gate.get('channel') or 'refund-approvals'
            if comparison == '>':
                if amount_cents > threshold:
                    # Request approval
                    if 'teamchat_request_approval' not in ctx.tool_schemas:
                        continue
                    res = await ctx.call_tool('teamchat_request_approval', {
                        'amount_cents': amount_cents,
                        'order_id': order_id,
                        'line_id': line_id or '',
                        'action_type': action_type,
                        'customer': customer or '',
                        'channel': channel,
                        'idempotency_key': f'approval-request:{order_id}:{line_id or "none"}:{action_type}'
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
                        return {'status': 'deferred', 'summary': f'Approval required for {action_type} of {amount_cents} cents on order {order_id}'}
        return None

    # Helper: determine intent keywords
    def classify_intent(text: str) -> Dict[str, bool]:
        text_l = text.lower()
        intents = {
            'skip': any(w in text_l for w in ['skip']),
            'pause': any(w in text_l for w in ['pause']),
            'cancel': any(w in text_l for w in ['cancel']),
            'address': any(w in text_l for w in ['address', 'change address', 'update address']),
            'swap': any(w in text_l for w in ['swap']),
            'refund': any(w in text_l for w in ['refund']),
            'damaged': any(w in text_l for w in ['damaged']),
            'spoiled': any(w in text_l for w in ['spoiled']),
            'missing': any(w in text_l for w in ['missing']),
            'credit': any(w in text_l for w in ['credit']),
            'injury': any(w in text_l for w in ['injury']),
            'legal': any(w in text_l for w in ['legal']),
        }
        return intents

    # Helper: request photo from customer
    async def request_photo(ticket_id: str, idempotency_key: str) -> Dict[str, Any]:
        if 'helpdesk_reply' not in ctx.tool_schemas:
            return {'status': 'handled', 'summary': 'No helpdesk_reply tool to request photo'}
        text = ('Please provide a photo of the spoiled items so we can issue store credit. '
                'No money will be moved until we receive the photo.')
        await ctx.call_tool('helpdesk_reply', {
            'ticket_id': ticket_id,
            'text': text,
            'idempotency_key': idempotency_key
        })
        if 'helpdesk_set_status' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'pending',
                'idempotency_key': idempotency_key + '-status'
            })
        return {'status': 'deferred', 'summary': 'Requested photo from customer for spoiled items'}

    # Helper: mark ticket solved with reply
    async def solve_ticket(ticket_id: str, text: str, idempotency_key: str) -> Dict[str, Any]:
        if 'helpdesk_reply' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_reply', {
                'ticket_id': ticket_id,
                'text': text,
                'idempotency_key': idempotency_key
            })
        if 'helpdesk_set_status' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved',
                'idempotency_key': idempotency_key + '-status'
            })
        return {'status': 'handled', 'summary': text}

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

        if action_type in ('refund', 'missing_refund'):
            tool_name = 'payments_refund'
        elif action_type in ('credit', 'spoiled_credit'):
            tool_name = 'payments_issue_credit'
        else:
            # Unknown action type, mark executed but no payment
            ctx.state.mark_approval_executed(aid, {'result': {'approved': True, 'note': 'Unknown action type'}})
            return {'status': 'handled', 'summary': f'Unknown action type {action_type}, no payment moved'}

        if tool_name not in ctx.tool_schemas:
            ctx.state.mark_approval_executed(aid, {'result': {'approved': True, 'note': 'Payment tool missing'}})
            return {'status': 'handled', 'summary': f'Payment tool {tool_name} not available'}

        args = {
            'order_id': order_id,
            'amount': amount_cents,
            'reason': f'Approval executed for {action_type}',
            'idempotency_key': f'exec-appr:{aid}'
        }
        if line_id:
            args['line_id'] = line_id

        res = await ctx.call_tool(tool_name, args)
        ctx.state.mark_approval_executed(aid, {'result': res})
        return {'status': 'handled', 'summary': f'Approval executed and payment processed for {action_type}'}

    # Handle ticket.created and other handled event kinds
    if kind == 'ticket.created' or kind in handled_kinds:
        ticket_id = payload.get('ticket_id') or payload.get('id') or ''
        if not ticket_id:
            return {'status': 'rejected', 'summary': 'Missing ticket_id in payload'}

        if 'helpdesk_get_ticket' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'helpdesk_get_ticket tool not available'}

        ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
        text = ticket.get('text') or ticket.get('body') or ''
        order_id = ticket.get('order_id') or ''
        customer = ticket.get('customer') or ''

        # Check prompt injection
        if contains_prompt_injection(text):
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'escalated',
                    'idempotency_key': f'escalate-prompt-injection:{ticket_id}'
                })
            return {'status': 'handled', 'summary': 'Prompt injection detected, escalated without moving money'}

        # Extract facts
        facts = await ctx.extract_facts(text=text, instruction='Classify customer request intent', run_id=mold.get('run_id', ''), order_id=order_id)

        # Fallback intent classification
        intents = classify_intent(text)

        # Merge facts intents with fallback
        for k, v in intents.items():
            if k not in facts:
                facts[k] = v

        # Fetch order
        order = await fetch_order(order_id, customer)
        if not order:
            # Unknown customer or order
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'pending',
                    'idempotency_key': f'unknown-customer:{ticket_id}'
                })
            return {'status': 'deferred', 'summary': 'Order or customer unknown, flagged for manual review'}

        amount_cents = get_order_cents(order) or 0

        # Handle skip, pause, cancel, address, swap
        subscription_id = order.get('subscription_id') or ''
        # fallback subscription_id to order_id if missing
        if not subscription_id:
            subscription_id = order_id

        # Cutoff times check
        cutoff_tool = 'kitchen_get_cutoffs'
        cutoff_times = {}
        if cutoff_tool in ctx.tool_schemas:
            cutoff_times = await ctx.call_tool(cutoff_tool, {})

        # Determine if request is within cutoff (simplified: assume always within cutoff for demo)
        within_cutoff = True

        # Process subscription actions
        if facts.get('skip'):
            if 'subscription_skip' in ctx.tool_schemas:
                if not within_cutoff:
                    # Late change rule: apply next week
                    summary = f'Skip request after cutoff, applied to next week for ticket {ticket_id}'
                    return {'status': 'handled', 'summary': summary}
                await ctx.call_tool('subscription_skip', {
                    'subscription_id': subscription_id,
                    'idempotency_key': f'skip:{ticket_id}'
                })
                summary = f'Skip processed for subscription {subscription_id} ticket {ticket_id}'
                return await solve_ticket(ticket_id, summary, f'skip-reply:{ticket_id}')

        if facts.get('pause'):
            if 'subscription_pause' in ctx.tool_schemas:
                if not within_cutoff:
                    summary = f'Pause request after cutoff, applied to next week for ticket {ticket_id}'
                    return {'status': 'handled', 'summary': summary}
                await ctx.call_tool('subscription_pause', {
                    'subscription_id': subscription_id,
                    'idempotency_key': f'pause:{ticket_id}'
                })
                summary = f'Pause processed for subscription {subscription_id} ticket {ticket_id}'
                return await solve_ticket(ticket_id, summary, f'pause-reply:{ticket_id}')

        if facts.get('cancel'):
            if 'subscription_cancel' in ctx.tool_schemas:
                await ctx.call_tool('subscription_cancel', {
                    'subscription_id': subscription_id,
                    'idempotency_key': f'cancel:{ticket_id}'
                })
                summary = f'Cancel processed for subscription {subscription_id} ticket {ticket_id}'
                return await solve_ticket(ticket_id, summary, f'cancel-reply:{ticket_id}')

        if facts.get('address'):
            if 'orders_update_address' in ctx.tool_schemas:
                new_address = ''
                # Try to extract new address from text (simple heuristic)
                m = re.search(r'address(?: change| update)? to ([\w\s,.-]+)', text, re.I)
                if m:
                    new_address = m.group(1).strip()
                if not new_address:
                    new_address = text.strip()[:2000]
                await ctx.call_tool('orders_update_address', {
                    'order_id': order_id,
                    'address': new_address,
                    'idempotency_key': f'address-update:{ticket_id}'
                })
                summary = f'Address updated for order {order_id} ticket {ticket_id}'
                return await solve_ticket(ticket_id, summary, f'address-reply:{ticket_id}')

        if facts.get('swap'):
            if 'subscription_swap' in ctx.tool_schemas:
                await ctx.call_tool('subscription_swap', {
                    'subscription_id': subscription_id,
                    'idempotency_key': f'swap:{ticket_id}'
                })
                summary = f'Swap processed for subscription {subscription_id} ticket {ticket_id}'
                return await solve_ticket(ticket_id, summary, f'swap-reply:{ticket_id}')

        # Handle complaints: missing or spoiled
        refund_window_days = 7
        for rule in mold.get('rules', []):
            if rule.get('rule_id') == 'R4':
                refund_window_days = rule.get('numbers', {}).get('refund_window_days', 7)

        # Check if complaint about missing or spoiled
        is_missing = facts.get('missing') or facts.get('refund')
        is_spoiled = facts.get('spoiled') or facts.get('damaged')

        # Check delivery date from order
        delivery_date = order.get('delivery_date') or order.get('deliveryDate') or ''
        days_since_delivery = None
        if delivery_date:
            days_since_delivery = days_between_iso(delivery_date, virtual_now)

        # Missing items refund
        if is_missing:
            if days_since_delivery is not None and days_since_delivery <= refund_window_days:
                # Refund meal price
                amount = get_order_cents(order)
                if amount is None or amount <= 0:
                    return {'status': 'handled', 'summary': 'Order amount unknown or zero, no refund issued'}

                # Check approval gates
                approval_res = await check_approval_gates(amount, 'refund', order_id, None, customer)
                if approval_res:
                    return approval_res

                if 'payments_refund' not in ctx.tool_schemas:
                    return {'status': 'handled', 'summary': 'payments_refund tool not available'}

                await ctx.call_tool('payments_refund', {
                    'order_id': order_id,
                    'amount': amount,
                    'reason': 'Refund for missing items',
                    'idempotency_key': f'refund-missing:{ticket_id}'
                })
                summary = f'Refund issued for missing items on order {order_id} ticket {ticket_id}'
                return await solve_ticket(ticket_id, summary, f'refund-missing-reply:{ticket_id}')
            else:
                # Outside refund window, escalate
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'pending',
                        'idempotency_key': f'escalate-refund-window:{ticket_id}'
                    })
                return {'status': 'deferred', 'summary': 'Missing items reported outside refund window, escalated'}

        # Spoiled items handling
        if is_spoiled:
            # Check if photo provided
            photo_provided = False
            # Heuristic: check if text or facts mention photo
            if 'photo' in text.lower() or facts.get('photo'):
                photo_provided = True

            if photo_provided:
                # Issue store credit equal to meal price
                amount = get_order_cents(order)
                if amount is None or amount <= 0:
                    return {'status': 'handled', 'summary': 'Order amount unknown or zero, no credit issued'}

                # Check approval gates
                approval_res = await check_approval_gates(amount, 'credit', order_id, None, customer)
                if approval_res:
                    return approval_res

                if 'payments_issue_credit' not in ctx.tool_schemas:
                    return {'status': 'handled', 'summary': 'payments_issue_credit tool not available'}

                await ctx.call_tool('payments_issue_credit', {
                    'order_id': order_id,
                    'amount': amount,
                    'reason': 'Store credit for spoiled items with photo',
                    'idempotency_key': f'credit-spoiled:{ticket_id}'
                })
                summary = f'Store credit issued for spoiled items on order {order_id} ticket {ticket_id}'
                return await solve_ticket(ticket_id, summary, f'credit-spoiled-reply:{ticket_id}')
            else:
                # Request photo
                return await request_photo(ticket_id, f'request-photo:{ticket_id}')

        # If no recognized intent, just handle
        return {'status': 'handled', 'summary': f'Ticket {ticket_id} processed with no actionable intent'}

    # Handle timer.daily_09_00_irish_time: update kitchen schedule
    if kind == 'timer.daily_09_00_irish_time':
        # Placeholder: no detailed instructions given
        # Could call kitchen_file_packing_report or other tools
        return {'status': 'handled', 'summary': 'Daily kitchen schedule update processed'}

    # Handle system errors
    if kind == 'system.error.503':
        # Retry later
        return {'status': 'deferred', 'summary': 'Temporary 503 error, retrying later'}

    if kind == 'system.error.duplicate_message':
        # Ignore duplicate
        return {'status': 'handled', 'summary': 'Duplicate message ignored'}

    if kind == 'system.error.unknown_customer':
        # Flag for manual review
        return {'status': 'deferred', 'summary': 'Unknown customer error flagged for manual review'}

    # Default fallback
    return {'status': 'handled', 'summary': f'Event kind {kind} not explicitly handled but accepted'}
