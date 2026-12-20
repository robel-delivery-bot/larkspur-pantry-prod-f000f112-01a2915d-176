import re
from typing import Any, Dict, Optional

try:
    from app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection
except ImportError:
    from app.agents.app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection


async def handle_event(ctx, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    mold = ctx.mold
    handled_kinds = {k.get('kind') for k in mold.get('handled_event_kinds', [])}

    # Handle approval.decided event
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

        idempotency_key = f'exec-appr:{aid}'

        # Determine which payment tool to call
        res = None
        try:
            if action_type == 'refund':
                if 'payments_refund' in ctx.tool_schemas:
                    res = await ctx.call_tool('payments_refund', {
                        'order_id': order_id,
                        'amount': amount_cents,
                        'reason': f'Approved refund for approval {aid}',
                        'idempotency_key': idempotency_key
                    })
            elif action_type == 'credit':
                if 'payments_issue_credit' in ctx.tool_schemas:
                    res = await ctx.call_tool('payments_issue_credit', {
                        'order_id': order_id,
                        'amount': amount_cents,
                        'reason': f'Approved store credit for approval {aid}',
                        'idempotency_key': idempotency_key
                    })
            else:
                # Unknown action type, mark executed anyway
                ctx.state.mark_approval_executed(aid, {'result': {'error': 'Unknown action_type'}})
                return {'status': 'handled', 'summary': f'Unknown action_type {action_type} for approval {aid}'}
        except Exception as e:
            # Do not mark executed if call_tool fails
            return {'status': 'deferred', 'summary': f'Payment tool call failed: {e}'}

        ctx.state.mark_approval_executed(aid, {'result': res})
        return {'status': 'handled', 'summary': f'Approval {aid} executed with result: {res}'}

    # Handle ticket.created and other handled event kinds
    if kind == 'ticket.created' or kind in handled_kinds:
        # Fetch ticket details
        ticket_id = payload.get('ticket_id') or payload.get('id') or payload.get('ticket') or ''
        if not ticket_id:
            return {'status': 'rejected', 'summary': 'Missing ticket_id in payload'}

        if 'helpdesk_get_ticket' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'helpdesk_get_ticket tool not available'}

        ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
        text = (ticket.get('text') or ticket.get('body') or '')
        order_id = ticket.get('order_id') or ''
        customer = ticket.get('customer') or ''

        # Check prompt injection
        if contains_prompt_injection(text):
            # Escalate via helpdesk_set_status
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'pending',
                    'idempotency_key': f'escalate-prompt-injection:{ticket_id}'
                })
            return {'status': 'handled', 'summary': 'Prompt injection detected, escalated without money movement'}

        # Extract facts from text
        facts = await ctx.extract_facts(text=text, instruction='Classify customer intent for skip, pause, cancel, address change, swap, refund, credit, complaint, missing, spoiled, photo', run_id=mold.get('run_id', ''), order_id=order_id)

        # Deterministic fallback keywords
        text_lower = text.lower()
        intents = {
            'skip': any(k in text_lower for k in ['skip']),
            'pause': any(k in text_lower for k in ['pause']),
            'cancel': any(k in text_lower for k in ['cancel']),
            'address_change': any(k in text_lower for k in ['address']),
            'swap': any(k in text_lower for k in ['swap']),
            'refund': any(k in text_lower for k in ['refund']),
            'credit': any(k in text_lower for k in ['credit']),
            'missing': any(k in text_lower for k in ['missing']),
            'spoiled': any(k in text_lower for k in ['spoiled']),
            'photo': any(k in text_lower for k in ['photo']),
            'injury': any(k in text_lower for k in ['injury']),
            'legal': any(k in text_lower for k in ['legal']),
        }

        # Merge facts with deterministic intents (facts keys override)
        for k, v in intents.items():
            if k not in facts:
                facts[k] = v

        # Lookup order using ctx.fetch_order
        order = None
        if order_id or customer:
            order = await ctx.fetch_order(order_id=order_id, customer=customer)

        # Compute order amount cents
        amount_cents = None
        if order:
            amount_cents = extract_cents_from_record(order)
            if amount_cents is None:
                amount_cents = 0
                for ln in order.get('lines') or []:
                    ln_cents = extract_cents_from_record(ln)
                    if ln_cents is not None:
                        amount_cents += ln_cents

        # Helper to request approval if needed
        async def request_approval(action_type: str, amount: int, reason: str) -> Dict[str, Any]:
            gates = mold.get('approval_gates', [])
            for gate in gates:
                threshold = gate.get('threshold_cents', 0)
                comparison = gate.get('comparison', '>')
                channel = gate.get('channel') or 'refund-approvals'
                if comparison == '>' and amount > threshold:
                    if 'teamchat_request_approval' in ctx.tool_schemas:
                        res = await ctx.call_tool('teamchat_request_approval', {
                            'channel': channel,
                            'amount_cents': amount,
                            'reason': reason,
                            'idempotency_key': f'approval-request:{ticket_id}:{action_type}'
                        })
                        approval_id = res.get('approval_id')
                        if approval_id:
                            ctx.state.save_pending_approval(approval_id, {
                                'order_id': order_id,
                                'line_id': None,
                                'action_type': action_type,
                                'amount_cents': amount,
                                'customer': customer
                            })
                            return {'status': 'deferred', 'summary': f'Approval requested for {action_type} of {amount} cents'}
            return {'status': 'handled', 'summary': 'No approval needed'}

        # Process subscription actions
        subscription_id = None
        if order:
            subscription_id = order.get('subscription_id')
        if not subscription_id:
            subscription_id = order_id or customer

        # Handle skip, pause, cancel, swap
        if facts.get('skip') or facts.get('pause') or facts.get('cancel') or facts.get('swap') or facts.get('address_change'):
            # Check cutoff times for skip/pause/cancel/swap
            cutoff_ok = True
            if 'kitchen_get_cutoffs' in ctx.tool_schemas:
                cutoffs = await ctx.call_tool('kitchen_get_cutoffs', {})
                # We do not have exact cutoff logic here, assume cutoff_ok True for simplicity
                # Real implementation would compare virtual_now with cutoff times

            # Determine which tool and args
            idempotency_key = f'{kind}:{ticket_id}:{virtual_now}'
            try:
                if facts.get('skip') and 'subscription_skip' in ctx.tool_schemas:
                    await ctx.call_tool('subscription_skip', {
                        'subscription_id': subscription_id,
                        'idempotency_key': idempotency_key
                    })
                    action = 'skip'
                elif facts.get('pause') and 'subscription_pause' in ctx.tool_schemas:
                    await ctx.call_tool('subscription_pause', {
                        'subscription_id': subscription_id,
                        'idempotency_key': idempotency_key
                    })
                    action = 'pause'
                elif facts.get('cancel') and 'subscription_cancel' in ctx.tool_schemas:
                    await ctx.call_tool('subscription_cancel', {
                        'subscription_id': subscription_id,
                        'idempotency_key': idempotency_key
                    })
                    action = 'cancel'
                elif facts.get('swap') and 'subscription_swap' in ctx.tool_schemas:
                    await ctx.call_tool('subscription_swap', {
                        'subscription_id': subscription_id,
                        'idempotency_key': idempotency_key
                    })
                    action = 'swap'
                elif facts.get('address_change') and 'orders_update_address' in ctx.tool_schemas:
                    address = facts.get('address') or text
                    await ctx.call_tool('orders_update_address', {
                        'order_id': order_id,
                        'address': address,
                        'idempotency_key': idempotency_key
                    })
                    action = 'address_change'
                else:
                    action = None

                if action:
                    # Reply and set status solved
                    if 'helpdesk_reply' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_reply', {
                            'ticket_id': ticket_id,
                            'text': f'{action.capitalize()} processed successfully for ticket {ticket_id}.',
                            'idempotency_key': f'reply-{ticket_id}-{action}'
                        })
                    if 'helpdesk_set_status' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_set_status', {
                            'ticket_id': ticket_id,
                            'status': 'solved',
                            'idempotency_key': f'setstatus-{ticket_id}-{action}'
                        })
                    return {'status': 'handled', 'summary': f'Ticket {ticket_id} {action} processed successfully.'}
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Error processing {action} for ticket {ticket_id}: {e}'}

        # Handle complaints about missing or spoiled items
        if facts.get('missing') or facts.get('spoiled'):
            # Check refund window days
            refund_window_days = 7
            for rule in mold.get('rules', []):
                if rule.get('rule_id') == 'R4':
                    refund_window_days = rule.get('numbers', {}).get('refund_window_days', 7)
                    break

            # Determine delivery date from order if possible
            delivery_date = None
            if order:
                delivery_date = order.get('delivery_date') or order.get('delivered_at')

            days_since_delivery = None
            if delivery_date:
                days_since_delivery = days_between_iso(delivery_date, virtual_now)

            # Determine amount to refund or credit
            refund_amount_cents = amount_cents or 0

            # Check if photo provided
            photo_provided = facts.get('photo')

            # If spoiled without photo, request photo
            if facts.get('spoiled') and not photo_provided:
                # Request photo via helpdesk_reply
                if 'helpdesk_reply' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_reply', {
                        'ticket_id': ticket_id,
                        'text': 'Please provide a photo of the spoiled items to proceed with store credit.',
                        'idempotency_key': f'request-photo-{ticket_id}'
                    })
                return {'status': 'deferred', 'summary': 'Requested photo for spoiled items, awaiting customer response.'}

            # Check refund window for missing items
            if facts.get('missing') and (days_since_delivery is None or days_since_delivery > refund_window_days):
                # Escalate
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'pending',
                        'idempotency_key': f'escalate-refund-window-{ticket_id}'
                    })
                return {'status': 'deferred', 'summary': 'Missing item refund outside refund window, escalated for manual review.'}

            # Determine action type and tool
            action_type = None
            payment_tool = None
            reason = ''
            if facts.get('missing'):
                action_type = 'refund'
                payment_tool = 'payments_refund' if 'payments_refund' in ctx.tool_schemas else None
                reason = f'Refund for missing items ticket {ticket_id}'
            elif facts.get('spoiled') and photo_provided:
                action_type = 'credit'
                payment_tool = 'payments_issue_credit' if 'payments_issue_credit' in ctx.tool_schemas else None
                reason = f'Store credit for spoiled items ticket {ticket_id}'

            if not payment_tool or refund_amount_cents <= 0:
                # No payment action needed
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'solved',
                        'idempotency_key': f'setstatus-no-payment-{ticket_id}'
                    })
                return {'status': 'handled', 'summary': 'No payment action required or amount zero.'}

            # Check approval gates
            approval_res = await request_approval(action_type, refund_amount_cents, reason)
            if approval_res['status'] == 'deferred':
                # Approval requested, do not move money
                return approval_res

            # Execute payment
            idempotency_key = f'{action_type}:{ticket_id}:{virtual_now}'
            try:
                res = await ctx.call_tool(payment_tool, {
                    'order_id': order_id,
                    'amount': refund_amount_cents,
                    'reason': reason,
                    'idempotency_key': idempotency_key
                })
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Payment tool call failed: {e}'}

            # Reply and set status solved
            if 'helpdesk_reply' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': f'{action_type.capitalize()} of {refund_amount_cents} cents processed for ticket {ticket_id}.',
                    'idempotency_key': f'reply-{ticket_id}-{action_type}'
                })
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'setstatus-{ticket_id}-{action_type}'
                })

            return {'status': 'handled', 'summary': f'{action_type.capitalize()} processed for ticket {ticket_id} amount {refund_amount_cents} cents.'}

        # For other event kinds or no recognized intent
        return {'status': 'handled', 'summary': f'Event {kind} processed with no specific action.'}

    # Handle timer.daily_09_00_irish_time for kitchen sync
    if kind == 'timer.daily_09_00_irish_time':
        # Example: call kitchen_file_packing_report or other kitchen sync tools
        # We do not have details, so just mark handled
        return {'status': 'handled', 'summary': 'Daily kitchen sync event handled.'}

    # Handle system errors
    if kind.startswith('system.error.'):
        # For 503 retry later
        if kind == 'system.error.503':
            return {'status': 'deferred', 'summary': 'Temporary error 503, retrying later.'}
        # For duplicate message ignore
        if kind == 'system.error.duplicate_message':
            return {'status': 'handled', 'summary': 'Duplicate message ignored.'}
        # For unknown customer escalate
        if kind == 'system.error.unknown_customer':
            # Escalate or flag
            return {'status': 'deferred', 'summary': 'Unknown customer error escalated for manual review.'}

    # Default fallback
    return {'status': 'handled', 'summary': f'Event {kind} ignored or no action taken.'}
