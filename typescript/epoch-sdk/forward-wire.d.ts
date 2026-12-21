/* Generated from the Platform monitoring OpenAPI. Do not edit. */

export type ForwardApproval =
  | {
      level: "every_order" | "new_trades" | "none";
    }
  | {
      level: "over_amount";
      amount: number;
    };

export interface ForwardWire {
  CreateForwardSession?: CreateForwardSession;
  ForwardSession?: ForwardSession;
  ForwardApproval?: ForwardApproval;
}
export interface CreateForwardSession {
  operation_id: string;
  options:
    | {
        mode: "alert";
        approval:
          | {
              level: "every_order" | "new_trades" | "none";
            }
          | {
              level: "over_amount";
              amount: number;
            };
        starting_cash: number;
        venue?: {
          gateway: string;
          account: string;
          venue_id: string;
          secret_ref: string;
        };
        risk?: {
          max_order_notional: number;
          max_position: number;
          max_bar_age_ms: number;
          dry_run: boolean;
        };
        period:
          | {
              kind: "expanding" | "fixed";
              start: string;
            }
          | {
              kind: "rolling";
            };
      }
    | {
        mode: "paper" | "live";
        approval:
          | {
              level: "every_order" | "new_trades" | "none";
            }
          | {
              level: "over_amount";
              amount: number;
            };
        starting_cash: number;
        venue: {
          gateway: string;
          account: string;
          venue_id: string;
          secret_ref: string;
        };
        risk: {
          max_order_notional: number;
          max_position: number;
          max_bar_age_ms: number;
          dry_run: boolean;
        };
        period: {
          kind: "expanding" | "fixed";
          start: string;
        };
      };
}
export interface ForwardSession {
  id: string;
  monitor_id: string;
  operation_id: string;
  options:
    | {
        mode: "alert";
        approval:
          | {
              level: "every_order" | "new_trades" | "none";
            }
          | {
              level: "over_amount";
              amount: number;
            };
        starting_cash: number;
        venue?: {
          gateway: string;
          account: string;
          venue_id: string;
          secret_ref: string;
        };
        risk?: {
          max_order_notional: number;
          max_position: number;
          max_bar_age_ms: number;
          dry_run: boolean;
        };
        period:
          | {
              kind: "expanding" | "fixed";
              start: string;
            }
          | {
              kind: "rolling";
            };
      }
    | {
        mode: "paper" | "live";
        approval:
          | {
              level: "every_order" | "new_trades" | "none";
            }
          | {
              level: "over_amount";
              amount: number;
            };
        starting_cash: number;
        venue: {
          gateway: string;
          account: string;
          venue_id: string;
          secret_ref: string;
        };
        risk: {
          max_order_notional: number;
          max_position: number;
          max_bar_age_ms: number;
          dry_run: boolean;
        };
        period: {
          kind: "expanding" | "fixed";
          start: string;
        };
      };
  state: "active" | "paused" | "stopped";
  created_at: number;
  last_refresh: number;
  last_run: string;
  last_processed_bar_ns: string;
  book_sha256: string;
}
