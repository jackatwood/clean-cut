// Clean Cut's picture-subtitle reader: reads the words in PNG pictures with Apple's
// built-in text recognition (Vision). Usage: cleancut-ocr < list.txt
// Each input line is a PNG path; each output line is JSON: {"i": <line number>, "text": "..."}.
import Foundation
import Vision
import ImageIO

let paths = (String(data: FileHandle.standardInput.readDataToEndOfFile(), encoding: .utf8) ?? "")
    .split(separator: "\n").map(String.init).filter { !$0.isEmpty }
var results = [String](repeating: "", count: paths.count)
let lock = NSLock()
var done = 0

func read(_ path: String) -> String {
    guard let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil),
          let image = CGImageSourceCreateImageAtIndex(src, 0, nil) else { return "" }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["en-US"]
    request.usesLanguageCorrection = true
    try? VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
    let lines = (request.results ?? [])
        .sorted { a, b in   // top line first, then left to right
            abs(a.boundingBox.midY - b.boundingBox.midY) > 0.25 * a.boundingBox.height
                ? a.boundingBox.midY > b.boundingBox.midY : a.boundingBox.minX < b.boundingBox.minX }
        .compactMap { $0.topCandidates(1).first?.string }
    return lines.joined(separator: "\n")
}

DispatchQueue.concurrentPerform(iterations: paths.count) { i in
    let text = read(paths[i])
    lock.lock()
    results[i] = text
    done += 1
    let line = try! JSONSerialization.data(withJSONObject: ["i": i, "text": text, "done": done])
    FileHandle.standardOutput.write(line + Data("\n".utf8))
    lock.unlock()
}
