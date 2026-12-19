pub mod archive;
pub mod authorization;
pub mod bridge;
pub mod cache;
pub mod client;
pub mod connection;
pub mod delivery;
pub mod pricing;
pub mod profile;
pub mod protocol;
pub mod reset;
pub mod scheduler;
pub mod settings;
pub mod synchronizer;
pub mod update;
pub mod vault;
pub mod worker;
pub mod workshop_summary;
pub mod workshop_prepared;
pub mod workshop_containers;
pub mod installation;
pub mod workshop_setup;

#[derive(Debug, thiserror::Error)]
pub enum Error {
    #[error("{}", .0.message)]
    WorkshopSetup(Box<workshop_setup::Failure>),
    #[error("Unsupported or invalid market data: {0}")]
    Invalid(&'static str),
    #[error("Local cache could not be read or written")]
    Database(#[from] rusqlite::Error),
    #[error("Local file could not be read or written")]
    Io(#[from] std::io::Error),
    #[error("Market data is not valid JSON")]
    Json(#[from] serde_json::Error),
    #[error("Server request failed; cached data remains available")]
    Network,
    #[error("This connection needs approval; sign in again in your browser")]
    Authentication,
    #[error("Connection approval was cancelled")]
    Cancelled,
    #[error("Connection approval was denied in your browser")]
    AuthorizationDenied,
    #[error("Connection approval expired; start again")]
    AuthorizationExpired,
    #[error("Desktop connection is temporarily unavailable; please try again later")]
    ServiceUnavailable,
    #[error("Workshop delivery is unavailable on the Market server. The server needs the Workshop API update; your folder permissions are not the cause.")]
    WorkshopUnavailable,
    #[error("Prepared prices are unavailable; the complete legacy summary remains supported")]
    PreparedUnavailable,
    #[error("Please wait before trying again")]
    RateLimited(u64),
    #[error("Market summaries are being prepared; synchronization will retry")]
    SummaryPreparing(u64),
    #[error("Server rejected the saved cursor; reset this market to synchronize again")]
    ResetRequired,
    #[error("Delivery exceeds {limit}: {actual} bytes/records exceeds {maximum}; previous data is preserved")]
    Capacity {
        limit: &'static str,
        actual: u64,
        maximum: u64,
    },
    #[error("Windows Credential Manager is unavailable")]
    Vault,
    #[error("No saved desktop connection; sign in in your browser")]
    CredentialMissing,
}

pub type Result<T> = std::result::Result<T, Error>;

pub mod performance;
