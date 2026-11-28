namespace Veval.Sdk;

/// <summary>
/// Thrown from a step when replay serves a recording of that step that failed in the recorded run, so the agent's retry
/// or fallback runs as it did then. It is not the original exception's type, so code that only catches a specific type
/// won't catch it; it carries what the recording kept about the failure instead: the message, the exception's class
/// name (<see cref="RecordedErrorType"/>) and its HTTP status (<see cref="RecordedStatusCode"/>), so a retry policy can
/// classify it. To throw a real exception type at a step, use <see cref="ReplayFault.Throw"/>.
/// </summary>
public class RecordedStepException : Exception
{
    public string StepName { get; }
    /// <summary>The error the recorded step failed with, or null when the recording didn't keep one.</summary>
    public string? RecordedError { get; }
    /// <summary>
    /// The class name of the exception the recorded step failed with, e.g. <c>HttpRequestException</c> or
    /// <c>AnthropicRateLimitException</c>; null for a trace recorded before SDKs kept it.
    /// </summary>
    public string? RecordedErrorType { get; }
    /// <summary>The HTTP status the recorded failure carried (e.g. 429 or 503), or null when it carried none.</summary>
    public int? RecordedStatusCode { get; }

    public RecordedStepException(string stepName, string? recordedError)
        : this(stepName, recordedError, null, null)
    {
    }

    public RecordedStepException(string stepName, string? recordedError, string? recordedErrorType, int? recordedStatusCode)
        : base($"Step '{stepName}' failed in the recorded run{Cause(recordedErrorType, recordedStatusCode)}: " +
               (recordedError ?? "no error message recorded"))
    {
        StepName = stepName;
        RecordedError = recordedError;
        RecordedErrorType = recordedErrorType;
        RecordedStatusCode = recordedStatusCode;
    }

    private static string Cause(string? type, int? status) => (type, status) switch
    {
        (null, null) => "",
        (_, null) => $" with {type}",
        (null, _) => $" with HTTP {status}",
        _ => $" with {type} (HTTP {status})",
    };
}
