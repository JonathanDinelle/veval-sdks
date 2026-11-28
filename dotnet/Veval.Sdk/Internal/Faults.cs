using System.Net;
using System.Reflection;
using System.Text.Json;

namespace Veval.Sdk.Internal;

internal static class Faults
{
    /// <summary>Step metadata key for the class name of the exception a step failed with.</summary>
    public const string ErrorTypeKey = "_error_type";
    /// <summary>Step metadata key for the HTTP status of the exception a step failed with, when it carried one.</summary>
    public const string HttpStatusKey = "_http_status";

    /// <summary>Whether replay served this step an injected fault (<see cref="ReplayOptions.Faults"/>).</summary>
    public static bool IsInjected(Step step) =>
        step.Metadata.TryGetValue("_source", out var source) && source as string == "fault";

    /// <summary>
    /// Whether replay served this step's error rather than the step running and failing: an injected fault, or a
    /// recorded failure replayed. Both are inputs the test scripted, not failures of the code under test.
    /// </summary>
    public static bool IsServedError(Step step) =>
        step.Status == "error" && step.Metadata.TryGetValue("_source", out var source) &&
        source as string is "fault" or "replay";

    /// <summary>Keeps what replay needs to describe this failure later: the exception's class and HTTP status.</summary>
    public static void RecordFailure(Step step, Exception ex)
    {
        step.Fail(ex.Message);
        step.Metadata[ErrorTypeKey] = ex.GetType().Name;
        if (HttpStatusOf(ex) is { } status) step.Metadata[HttpStatusKey] = status;
    }

    /// <summary>
    /// The HTTP status an exception carries: <see cref="HttpRequestException.StatusCode"/>, or a public
    /// <c>StatusCode</c> or <c>Status</c> property, as API clients such as Anthropic's expose it.
    /// </summary>
    public static int? HttpStatusOf(Exception ex)
    {
        if (ex is HttpRequestException { StatusCode: { } code }) return (int)code;
        foreach (var name in new[] { "StatusCode", "Status" })
        {
            var property = ex.GetType().GetProperty(name, BindingFlags.Public | BindingFlags.Instance);
            if (property == null || property.GetIndexParameters().Length > 0) continue;
            object? value;
            try { value = property.GetValue(ex); }
            catch (Exception) { continue; }
            var status = value switch
            {
                HttpStatusCode c => (int)c,
                int i => i,
                _ => (int?)null,
            };
            if (status is >= 100 and <= 599) return status;
        }
        return null;
    }

    /// <summary>The recorded exception class of a failed step, or null when the recording didn't keep one.</summary>
    public static string? RecordedErrorType(StepData step) =>
        step.Metadata.TryGetValue(ErrorTypeKey, out var value) ? value switch
        {
            string s => s,
            JsonElement { ValueKind: JsonValueKind.String } el => el.GetString(),
            _ => null,
        } : null;

    /// <summary>The recorded HTTP status of a failed step, or null when the recording didn't keep one.</summary>
    public static int? RecordedHttpStatus(StepData step) =>
        step.Metadata.TryGetValue(HttpStatusKey, out var value) ? value switch
        {
            int i => i,
            long l => (int)l,
            JsonElement { ValueKind: JsonValueKind.Number } el when el.TryGetInt32(out var n) => n,
            _ => null,
        } : null;
}
