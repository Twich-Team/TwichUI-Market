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
    #[error("The Market server is taking too long to answer; cached data remains available")]
    Timeout,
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

impl Error {
    /// A server that was reached but did not finish in time is slow, not unreachable.
    /// A connection that never opened stays a network failure.
    pub(crate) fn request(error: reqwest::Error) -> Self {
        if error.is_timeout() && !error.is_connect() { Self::Timeout } else { Self::Network }
    }
    /// The same distinction while reading a response body.
    pub(crate) fn response_body(error: std::io::Error) -> Self {
        let timed_out = error.kind() == std::io::ErrorKind::TimedOut
            || error.get_ref().and_then(|inner| inner.downcast_ref::<reqwest::Error>())
                .is_some_and(reqwest::Error::is_timeout);
        if timed_out { Self::Timeout } else { Self::Network }
    }
}

pub mod performance;

#[cfg(test)]
mod request_error_tests {
    use super::Error;
    use std::io::Read;
    use std::time::Duration;

    fn client() -> reqwest::blocking::Client {
        reqwest::blocking::Client::builder().no_proxy().timeout(Duration::from_millis(200)).build().unwrap()
    }

    #[test]
    fn a_server_that_never_answers_is_slow_and_a_closed_port_is_unreachable() {
        // The listener's backlog completes the connection and nothing ever replies.
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}/", listener.local_addr().unwrap());
        let slow = client().get(&url).send().unwrap_err();
        assert!(matches!(Error::request(slow), Error::Timeout));
        drop(listener);
        // Windows retries a refused connection for about two seconds, so allow the
        // connection to fail on its own before any request limit is reached.
        let closed = reqwest::blocking::Client::builder().no_proxy()
            .connect_timeout(Duration::from_secs(10)).timeout(Duration::from_secs(30))
            .build().unwrap().get(&url).send().unwrap_err();
        assert!(matches!(Error::request(closed), Error::Network));
    }

    #[test]
    fn a_body_that_stops_arriving_is_slow() {
        use std::io::Write;
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}/", listener.local_addr().unwrap());
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut request = [0; 4096];
            let _ = stream.read(&mut request);
            stream.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc").unwrap();
            std::thread::sleep(Duration::from_millis(600));
        });
        let mut bytes = Vec::new();
        let error = client().get(&url).send().unwrap().read_to_end(&mut bytes).unwrap_err();
        assert!(matches!(Error::response_body(error), Error::Timeout));
        server.join().unwrap();
    }
}
