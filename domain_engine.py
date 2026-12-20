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

        try:
            if action_type == 'refund':
                if 'payments_refund' not in ctx.tool_schemas:
                    return {'status': 'rejected', 'summary': 'payments_refund tool not available'}
                res = await ctx.call_tool('payments_refund', {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': f'Approved refund for approval {aid}',
                    'idempotency_key': idempotency_key
                })
            elif action_type == 'credit':
                if 'payments_issue_credit' not in ctx.tool_schemas:
                    return {'status': 'rejected', 'summary': 'payments_issue_credit tool not available'}
                res = await ctx.call_tool('payments_issue_credit', {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': f'Approved store credit for approval {aid}',
                    'idempotency_key': idempotency_key
                })
            else:
                return {'status': 'handled', 'summary': f'Unknown action_type {action_type} for approval {aid}'}
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Payment tool call failed: {e}'}

        ctx.state.mark_approval_executed(aid, {'result': res})
        return {'status': 'handled', 'summary': f'Approval {aid} executed successfully'}

    # Handle ticket.created and other handled event kinds
    if kind == 'ticket.created' or kind in handled_kinds:
        # Fetch ticket details
        ticket_id = payload.get('ticket_id') or payload.get('id') or payload.get('ticket') or ''
        if not ticket_id:
            return {'status': 'rejected', 'summary': 'Missing ticket_id in payload'}

        if 'helpdesk_get_ticket' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'helpdesk_get_ticket tool not available'}

        ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
        text = (ticket.get('text') or ticket.get('body') or '').strip()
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
        facts = await ctx.extract_facts(text=text, instruction='Classify customer request intent', run_id=mold.get('run_id', ''), order_id=order_id)

        # Deterministic fallback intent keywords
        text_lower = text.lower()
        intents = {
            'skip': any(k in text_lower for k in ['skip']),
            'pause': any(k in text_lower for k in ['pause']),
            'cancel': any(k in text_lower for k in ['cancel']),
            'address_change': any(k in text_lower for k in ['address']),
            'swap': any(k in text_lower for k in ['swap']),
            'refund': any(k in text_lower for k in ['refund']),
            'damaged': any(k in text_lower for k in ['damaged']),
            'spoiled': any(k in text_lower for k in ['spoiled']),
            'missing': any(k in text_lower for k in ['missing']),
            'credit': any(k in text_lower for k in ['credit']),
            'injury': any(k in text_lower for k in ['injury']),
            'legal': any(k in text_lower for k in ['legal']),
        }

        # Merge facts intent with fallback
        intent = facts.get('intent') or ''
        # If no intent from facts, pick first matching fallback
        if not intent:
            for key, val in intents.items():
                if val:
                    intent = key
                    break

        # Lookup order using ctx.fetch_order
        order = None
        if order_id and customer:
            order = await ctx.fetch_order(order_id=order_id, customer=customer)
        elif order_id:
            order = await ctx.fetch_order(order_id=order_id)
        elif customer:
            order = await ctx.fetch_order(customer=customer)

        # Compute amount cents
        amount_cents = None
        if order:
            amount_cents = extract_cents_from_record(order)
            if amount_cents is None:
                amount_cents = 0
                for ln in order.get('lines') or []:
                    ln_cents = extract_cents_from_record(ln)
                    if ln_cents is not None:
                        amount_cents += ln_cents

        # Approval gate check helper
        def approval_required(amount: int) -> Optional[Dict[str, Any]]:
            gates = mold.get('approval_gates', [])
            for gate in gates:
                threshold = gate.get('threshold_cents', 0)
                comparison = gate.get('comparison', '>')
                channel = gate.get('channel') or 'refund-approvals'
                if comparison == '>':
                    if amount > threshold:
                        return {'channel': channel, 'threshold': threshold, 'comparison': comparison}
                elif comparison == '>=':
                    if amount >= threshold:
                        return {'channel': channel, 'threshold': threshold, 'comparison': comparison}
            return None

        # Handle intents
        # For skip, pause, cancel, address_change, swap: subscription actions
        subscription_id = None
        if order:
            subscription_id = order.get('subscription_id')
        if not subscription_id and order_id and customer:
            subscription_id = order_id  # fallback to order_id if no subscription_id

        # Helper to request approval
        async def request_approval(action_type: str, amount: int, reason: str) -> Dict[str, Any]:
            if 'teamchat_request_approval' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'teamchat_request_approval tool not available'}
            res = await ctx.call_tool('teamchat_request_approval', {
                'channel': 'refund-approvals',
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
            else:
                return {'status': 'rejected', 'summary': 'Failed to request approval'}

        # Handle skip
        if intent == 'skip':
            if not subscription_id:
                return {'status': 'rejected', 'summary': 'Missing subscription_id for skip'}
            if 'subscription_skip' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'subscription_skip tool not available'}
            idempotency_key = f'skip:{ticket_id}'
            await ctx.call_tool('subscription_skip', {
                'subscription_id': subscription_id,
                'idempotency_key': idempotency_key
            })
            if 'helpdesk_reply' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': f'Subscription skip processed for subscription {subscription_id}.',
                    'idempotency_key': f'reply-skip:{ticket_id}'
                })
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'setstatus-skip:{ticket_id}'
                })
            return {'status': 'handled', 'summary': f'Skip processed for subscription {subscription_id} on ticket {ticket_id}'}

        # Handle pause
        if intent == 'pause':
            if not subscription_id:
                return {'status': 'rejected', 'summary': 'Missing subscription_id for pause'}
            if 'subscription_pause' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'subscription_pause tool not available'}
            idempotency_key = f'pause:{ticket_id}'
            await ctx.call_tool('subscription_pause', {
                'subscription_id': subscription_id,
                'idempotency_key': idempotency_key
            })
            if 'helpdesk_reply' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': f'Subscription pause processed for subscription {subscription_id}.',
                    'idempotency_key': f'reply-pause:{ticket_id}'
                })
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'setstatus-pause:{ticket_id}'
                })
            return {'status': 'handled', 'summary': f'Pause processed for subscription {subscription_id} on ticket {ticket_id}'}

        # Handle cancel
        if intent == 'cancel':
            if not subscription_id:
                return {'status': 'rejected', 'summary': 'Missing subscription_id for cancel'}
            if 'subscription_cancel' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'subscription_cancel tool not available'}
            idempotency_key = f'cancel:{ticket_id}'
            await ctx.call_tool('subscription_cancel', {
                'subscription_id': subscription_id,
                'idempotency_key': idempotency_key
            })
            if 'helpdesk_reply' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': f'Subscription cancel processed for subscription {subscription_id}.',
                    'idempotency_key': f'reply-cancel:{ticket_id}'
                })
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'setstatus-cancel:{ticket_id}'
                })
            return {'status': 'handled', 'summary': f'Cancel processed for subscription {subscription_id} on ticket {ticket_id}'}

        # Handle address change
        if intent == 'address_change':
            if not order_id:
                return {'status': 'rejected', 'summary': 'Missing order_id for address change'}
            if 'orders_update_address' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'orders_update_address tool not available'}
            # Extract new address from text or facts
            new_address = facts.get('address') or ''
            if not new_address:
                # Try regex fallback for address
                match = re.search(r'address(?: change)? to[:]?\s*(.+)', text, re.I)
                if match:
                    new_address = match.group(1).strip()
            if not new_address:
                return {'status': 'rejected', 'summary': 'No new address found in ticket text'}
            idempotency_key = f'address-change:{ticket_id}'
            await ctx.call_tool('orders_update_address', {
                'order_id': order_id,
                'address': new_address,
                'idempotency_key': idempotency_key
            })
            if 'helpdesk_reply' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': f'Address updated to "{new_address}" for order {order_id}.',
                    'idempotency_key': f'reply-address:{ticket_id}'
                })
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'setstatus-address:{ticket_id}'
                })
            return {'status': 'handled', 'summary': f'Address change processed for order {order_id} on ticket {ticket_id}'}

        # Handle swap
        if intent == 'swap':
            if not subscription_id:
                return {'status': 'rejected', 'summary': 'Missing subscription_id for swap'}
            if 'subscription_swap' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'subscription_swap tool not available'}
            idempotency_key = f'swap:{ticket_id}'
            await ctx.call_tool('subscription_swap', {
                'subscription_id': subscription_id,
                'idempotency_key': idempotency_key
            })
            if 'helpdesk_reply' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': f'Subscription swap processed for subscription {subscription_id}.',
                    'idempotency_key': f'reply-swap:{ticket_id}'
                })
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'setstatus-swap:{ticket_id}'
                })
            return {'status': 'handled', 'summary': f'Swap processed for subscription {subscription_id} on ticket {ticket_id}'}

        # Handle complaints about missing or spoiled items
        if intent in ('missing', 'spoiled', 'damaged', 'refund', 'credit'):
            # Determine refund window days
            refund_window_days = 7
            for rule in mold.get('rules', []):
                if rule.get('rule_id') == 'R4':
                    refund_window_days = rule.get('numbers', {}).get('refund_window_days', 7)
                    break

            # Check delivery date from order
            delivery_date = None
            if order:
                delivery_date = order.get('delivery_date') or order.get('delivered_at')

            days_since_delivery = None
            if delivery_date:
                days_since_delivery = days_between_iso(delivery_date, virtual_now)

            # Determine if photo provided
            photo_provided = False
            # Check facts for photo evidence
            if facts.get('photo_provided') or facts.get('photo_url'):
                photo_provided = True
            else:
                # fallback regex for photo mention
                if re.search(r'photo|picture|image', text_lower):
                    photo_provided = True

            # Determine action: refund or credit
            # Missing items: refund if within window
            # Spoiled items with photo: store credit
            # Spoiled items without photo: request photo

            # Calculate amount to refund or credit
            amount = amount_cents or 0
            if amount <= 0:
                # fallback to 100 cents minimum to avoid zero
                amount = 100

            # Check approval required
            approval_gate = approval_required(amount)

            # Missing items refund
            if intent == 'missing':
                if days_since_delivery is not None and days_since_delivery <= refund_window_days:
                    # Refund to card
                    if approval_gate:
                        return await request_approval('refund', amount, f'Refund for missing items on ticket {ticket_id}')
                    if 'payments_refund' not in ctx.tool_schemas:
                        return {'status': 'rejected', 'summary': 'payments_refund tool not available'}
                    idempotency_key = f'refund-missing:{ticket_id}'
                    await ctx.call_tool('payments_refund', {
                        'order_id': order_id,
                        'amount': amount,
                        'reason': f'Refund for missing items on ticket {ticket_id}',
                        'idempotency_key': idempotency_key
                    })
                    if 'helpdesk_reply' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_reply', {
                            'ticket_id': ticket_id,
                            'text': f'Refund of {amount} cents issued for missing items.',
                            'idempotency_key': f'reply-refund-missing:{ticket_id}'
                        })
                    if 'helpdesk_set_status' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_set_status', {
                            'ticket_id': ticket_id,
                            'status': 'solved',
                            'idempotency_key': f'setstatus-refund-missing:{ticket_id}'
                        })
                    return {'status': 'handled', 'summary': f'Refund issued for missing items on ticket {ticket_id}'}
                else:
                    # Outside refund window: escalate
                    if 'helpdesk_set_status' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_set_status', {
                            'ticket_id': ticket_id,
                            'status': 'pending',
                            'idempotency_key': f'escalate-refund-window:{ticket_id}'
                        })
                    return {'status': 'deferred', 'summary': 'Missing items reported outside refund window, escalated'}

            # Spoiled items
            if intent in ('spoiled', 'damaged'):
                if photo_provided:
                    # Issue store credit
                    if approval_gate:
                        return await request_approval('credit', amount, f'Store credit for spoiled items on ticket {ticket_id}')
                    if 'payments_issue_credit' not in ctx.tool_schemas:
                        return {'status': 'rejected', 'summary': 'payments_issue_credit tool not available'}
                    idempotency_key = f'credit-spoiled:{ticket_id}'
                    await ctx.call_tool('payments_issue_credit', {
                        'order_id': order_id,
                        'amount': amount,
                        'reason': f'Store credit for spoiled items on ticket {ticket_id}',
                        'idempotency_key': idempotency_key
                    })
                    if 'helpdesk_reply' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_reply', {
                            'ticket_id': ticket_id,
                            'text': f'Store credit of {amount} cents issued for spoiled items.',
                            'idempotency_key': f'reply-credit-spoiled:{ticket_id}'
                        })
                    if 'helpdesk_set_status' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_set_status', {
                            'ticket_id': ticket_id,
                            'status': 'solved',
                            'idempotency_key': f'setstatus-credit-spoiled:{ticket_id}'
                        })
                    return {'status': 'handled', 'summary': f'Store credit issued for spoiled items on ticket {ticket_id}'}
                else:
                    # Request photo
                    if 'helpdesk_reply' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_reply', {
                            'ticket_id': ticket_id,
                            'text': 'Please provide a photo of the spoiled items to proceed with store credit.',
                            'idempotency_key': f'request-photo:{ticket_id}'
                        })
                    if 'helpdesk_set_status' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_set_status', {
                            'ticket_id': ticket_id,
                            'status': 'pending',
                            'idempotency_key': f'setstatus-request-photo:{ticket_id}'
                        })
                    return {'status': 'deferred', 'summary': 'Requested photo for spoiled items, awaiting customer response'}

        # If no recognized intent or no action taken
        return {'status': 'handled', 'summary': f'No actionable intent found for ticket {ticket_id}'}

    # Handle timer.daily_09_00_irish_time for kitchen sync
    if kind == 'timer.daily_09_00_irish_time':
        # If kitchen_get_cutoffs tool exists, fetch cutoffs and update kitchen schedule
        if 'kitchen_get_cutoffs' in ctx.tool_schemas and 'kitchen_file_packing_report' in ctx.tool_schemas:
            cutoffs = await ctx.call_tool('kitchen_get_cutoffs', {})
            # Compose summary
            summary = f'Packing cutoff times fetched: {cutoffs}'
            # File packing report for the week (use virtual_now ISO week)
            week = virtual_now[:10]  # YYYY-MM-DD
            idempotency_key = f'packing-report:{week}'
            await ctx.call_tool('kitchen_file_packing_report', {
                'week': week,
                'summary': summary,
                'idempotency_key': idempotency_key
            })
            return {'status': 'handled', 'summary': 'Kitchen packing cutoff times updated'}
        else:
            return {'status': 'handled', 'summary': 'Kitchen tools not available for daily cutoff update'}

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
            # Could escalate or flag
            return {'status': 'deferred', 'summary': 'Unknown customer, flagged for manual review'}

    # Default fallback
    return {'status': 'handled', 'summary': f'Event kind {kind} processed with no specific action'}
