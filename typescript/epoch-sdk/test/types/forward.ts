import { ForwardSessionClient, type CreateForwardSession, type ForwardApproval } from '../../forward.js'
const client = new ForwardSessionClient({ baseUrl: 'https://api.test.epoch.trade', token: 'test-token' })
const id = 'a'.repeat(32)
const alert: CreateForwardSession = { operation_id: 'one', options: { mode: 'alert', starting_cash: 10,
  period: { kind: 'expanding', start: '2024-01-02' }, approval: { level: 'new_trades' } } }
void client.create(id, alert)
// @ts-expect-error Trading requires the venue account, secret reference, and risk limits.
const paper: CreateForwardSession = { operation_id: 'two', options: { mode: 'paper', starting_cash: 10, period: { kind: 'fixed', start: '2024-01-02' }, approval: { level: 'none' } } }
// @ts-expect-error The amount is required for threshold-based approval.
const approval: ForwardApproval = { level: 'over_amount' }
void paper; void approval
