// Clean Cut's line checker: asks Apple's on-device AI (Apple Intelligence) whether each caught
// word really needs muting. Nothing leaves the Mac.
// stdin: one JSON object per line {"id": n, "word": "...", "line": "...", "before": "...", "after": "..."}
// stdout: one JSON object per line {"id": n, "mute": true/false, "why": "..."} or {"id": n, "error": "..."}
import Foundation
import FoundationModels

func emit(_ o: [String: Any]) {
    if let d = try? JSONSerialization.data(withJSONObject: o) {
        FileHandle.standardOutput.write(d + Data("\n".utf8))
    }
}

@available(macOS 26.0, *)
func verdictSchema() throws -> GenerationSchema {   // built by hand: the @Generable macro needs full Xcode
    let use = DynamicGenerationSchema(name: "Use", anyOf: ["exclamation", "swearing", "faith or thanks", "ordinary meaning"])
    let root = DynamicGenerationSchema(name: "Verdict", properties: [
        .init(name: "why", description: "What the word means in this line, in at most 10 words",
              schema: DynamicGenerationSchema(type: String.self)),
        .init(name: "use", description: "How the word is used", schema: use)])
    return try GenerationSchema(root: root, dependencies: [])
}

let rules = """
You help a family movie filter. A word was caught in a line of movie dialogue. Say how that word is used.
"exclamation": God, Jesus or Christ blurted out in shock, anger, awe or annoyance, not talking to or about God. \
Examples: "Oh my God, look out!", "Oh, God.", "God, I hate this", "Jesus Christ, not again!", \
"For God's sake, move", "I swear to God", "Good God!"
"swearing": a curse, an insult or a crude word. Examples: "What the hell", "Go to hell", "You ass", "damn it".
"faith or thanks": thanking, praying to, blessing by, or talking about God, a god, Jesus or religion. \
Examples: "Thank God you're safe", "God bless you", "I pray to God", "Jesus loves you", "He's a god of thunder".
"ordinary meaning": a harmless meaning or a name. Examples: "The ass carried the load" (donkey), \
"heaven and hell" (the place), "Dick Grayson" (name), "the dog had puppies, the bitch is healthy" (female dog), \
"a cock crowed" (rooster).
If you aren't sure, answer "swearing".
"""

@main
struct Judge {
    static func main() async {
        guard #available(macOS 26.0, *) else { emit(["unavailable": "needs macOS 26 or newer"]); return }
        let model = SystemLanguageModel(guardrails: .permissiveContentTransformations)
        guard case .available = model.availability else {
            emit(["unavailable": "Apple Intelligence is off or not supported on this Mac"]); return
        }
        if CommandLine.arguments.contains("--check") { emit(["ready": true]); return }
        guard let schema = try? verdictSchema() else { emit(["unavailable": "the AI couldn't start"]); return }
        while let raw = readLine() {
            guard let d = raw.data(using: .utf8),
                  let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any], let id = o["id"] else { continue }
            func s(_ k: String) -> String { o[k] as? String ?? "" }
            let ask = "How is the word \"\(s("word"))\" used in Line?"
            // Every line gets an answer if at all possible: if the AI balks, ask again in other words.
            let prompts = ["Line before: \(s("before"))\nLine: \(s("line"))\nLine after: \(s("after"))\n\n\(ask)",
                           "Line: \(s("line"))\n\n\(ask)",
                           "A character in a movie says: \"\(s("line"))\"\n\nIs \"\(s("word"))\" an exclamation, swearing, faith or thanks, or an ordinary meaning here?",
                           "Movie subtitle: \(s("line").lowercased())\n\nHow is \"\(s("word").lowercased())\" used in this subtitle?",
                           "Subtitle: \(s("line"))\n\nHow is the caught word used?"]
            var failure = ""
            for prompt in prompts {
                do {
                    let session = LanguageModelSession(model: model, instructions: rules)
                    let r = try await session.respond(to: prompt, schema: schema, options: GenerationOptions(samplingMode: .greedy))
                    let use = try r.content.value(String.self, forProperty: "use")
                    let why = try r.content.value(String.self, forProperty: "why")
                    emit(["id": id, "mute": use == "swearing" || use == "exclamation", "use": use, "why": why])
                    failure = ""
                    break
                } catch { failure = "\(error)".prefix(200).description }
            }
            if !failure.isEmpty { emit(["id": id, "error": failure]) }
        }
    }
}
