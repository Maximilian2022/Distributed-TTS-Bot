#include "mecari/ttsbot_bridge/mecari_bridge.h"

#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <string>
#include <utility>
#include <vector>

#include "absl/status/status.h"
#include "absl/status/statusor.h"
#include "absl/strings/numbers.h"
#include "absl/strings/str_cat.h"
#include "absl/strings/str_split.h"
#include "absl/strings/string_view.h"
#include "mecari/corpus.pb.h"
#include "mecari/filesystem.h"
#include "mecari/input_normalization.h"
#include "mecari/japanese_analyzer_linear.h"
#include "mecari/japanese_analyzer_linear_resources.h"
#include "mecari/japanese_lattice_mecari.h"
#include "mecari/japanese_node_mecari.h"
#include "mecari/pitch_accent/japanese_accent_label.h"
#include "mecari/web_demo/wasm_icu_init.h"
#include "unicode/edits.h"
#include "unicode/utypes.h"

// C++ 例外が extern "C" 境界を越えると std::terminate でプロセス (Bot 本体) ごと落ちるため、
// 例外が有効なビルドでは公開関数の入口ですべて捕捉する (-fno-exceptions ビルドでもコンパイル可能に保つ)。
#if defined(__cpp_exceptions) || defined(__EXCEPTIONS)
#define MECARI_BRIDGE_HAS_EXCEPTIONS 1
#else
#define MECARI_BRIDGE_HAS_EXCEPTIONS 0
#endif

namespace {

using AnalyzerT = mecari::JapaneseAnalyzerLinear<mecari::JapaneseLatticeMecari>;

struct BridgeHandle {
  std::unique_ptr<AnalyzerT> analyzer;
};

struct ConstraintSpan {
  size_t begin = 0;
  size_t end = 0;
  std::string pron;
};

struct SegmentMap {
  size_t raw_begin = 0;
  size_t raw_end = 0;
  size_t norm_begin = 0;
  size_t norm_end = 0;
  std::string norm_text;
  icu::Edits edits;
};

void AppendJsonEscaped(std::string* out, absl::string_view sv) {
  out->push_back('"');
  for (unsigned char c : sv) {
    switch (c) {
      case '"':
        out->append("\\\"");
        break;
      case '\\':
        out->append("\\\\");
        break;
      case '\b':
        out->append("\\b");
        break;
      case '\f':
        out->append("\\f");
        break;
      case '\n':
        out->append("\\n");
        break;
      case '\r':
        out->append("\\r");
        break;
      case '\t':
        out->append("\\t");
        break;
      default:
        if (c < 0x20) {
          char buf[8];
          snprintf(buf, sizeof(buf), "\\u%04x", static_cast<unsigned int>(c));
          out->append(buf);
        } else {
          out->push_back(static_cast<char>(c));
        }
        break;
    }
  }
  out->push_back('"');
}

char* AllocCStr(const std::string& s) {
  char* out = static_cast<char*>(std::malloc(s.size() + 1));
  if (out) {
    std::memcpy(out, s.data(), s.size());
    out[s.size()] = '\0';
  }
  return out;
}

std::string MakeErrorJson(absl::string_view msg) {
  std::string out = "{\"ok\":false,\"error\":";
  AppendJsonEscaped(&out, msg);
  out.push_back('}');
  return out;
}

bool MapEditSpan(const icu::Edits& edits, size_t norm_begin, size_t norm_end,
                 size_t norm_limit, size_t raw_limit, size_t* out_begin,
                 size_t* out_end) {
  if (!edits.hasChanges()) {
    *out_begin = std::min(norm_begin, raw_limit);
    *out_end = std::clamp(norm_end, *out_begin, raw_limit);
    return true;
  }
  if (norm_begin >= norm_end) {
    icu::Edits::Iterator it = edits.getFineIterator();
    UErrorCode err = U_ZERO_ERROR;
    int32_t src = it.sourceIndexFromDestinationIndex(
        static_cast<int32_t>(std::min(norm_begin, norm_limit)), err);
    if (U_FAILURE(err)) return false;
    size_t pos = std::min(static_cast<size_t>(std::max<int32_t>(0, src)), raw_limit);
    *out_begin = pos;
    *out_end = pos;
    return true;
  }
  icu::Edits::Iterator it = edits.getFineIterator();
  UErrorCode err = U_ZERO_ERROR;
  if (!it.findDestinationIndex(static_cast<int32_t>(norm_begin), err) ||
      U_FAILURE(err)) {
    return false;
  }
  size_t ob = it.hasChange()
                  ? static_cast<size_t>(it.sourceIndex())
                  : static_cast<size_t>(it.sourceIndex()) +
                        (norm_begin - static_cast<size_t>(it.destinationIndex()));
  if (!it.findDestinationIndex(static_cast<int32_t>(norm_end - 1), err) ||
      U_FAILURE(err)) {
    return false;
  }
  size_t oe = it.hasChange()
                  ? static_cast<size_t>(it.sourceIndex() + it.oldLength())
                  : static_cast<size_t>(it.sourceIndex()) +
                        (norm_end - static_cast<size_t>(it.destinationIndex()));
  *out_begin = std::min(ob, raw_limit);
  *out_end = std::clamp(oe, *out_begin, raw_limit);
  return true;
}

std::vector<ConstraintSpan> ParseConstraints(absl::string_view tsv,
                                             size_t text_len) {
  std::vector<ConstraintSpan> spans;
  if (tsv.empty()) return spans;
  for (absl::string_view line : absl::StrSplit(tsv, '\n', absl::SkipEmpty())) {
    std::vector<absl::string_view> cols = absl::StrSplit(line, '\t');
    if (cols.size() < 3) continue;
    size_t b = 0, e = 0;
    if (!absl::SimpleAtoi(cols[0], &b) || !absl::SimpleAtoi(cols[1], &e)) {
      continue;
    }
    if (b >= e || e > text_len || cols[2].empty()) continue;
    spans.push_back(ConstraintSpan{b, e, std::string(cols[2])});
  }
  std::sort(spans.begin(), spans.end(),
            [](const ConstraintSpan& a, const ConstraintSpan& b) {
              return a.begin < b.begin;
            });
  // 重複・交差区間を安全に除外
  std::vector<ConstraintSpan> clean;
  size_t last_end = 0;
  for (auto& sp : spans) {
    if (sp.begin >= last_end) {
      last_end = sp.end;
      clean.push_back(std::move(sp));
    }
  }
  return clean;
}

std::string SerializeNodesJson(
    absl::string_view raw_text, const mecari::JapaneseLatticeMecari& lattice,
    const std::vector<mecari::JapaneseNodeMecari*>& nodes,
    const std::vector<SegmentMap>& segs, bool constrained) {
  const absl::string_view lat_str = lattice.text().str();
  std::string out;
  out.reserve(raw_text.size() * 4 + 128);
  out.append("{\"ok\":true,\"constrained\":");
  out.append(constrained ? "true" : "false");
  out.append(",\"tokens\":[");

  bool first_tok = true;
  size_t prev_orig_end = 0;

  for (const mecari::JapaneseNodeMecari* node : nodes) {
    if (!node) continue;
    const size_t lat_begin =
        static_cast<size_t>(node->surface().data() - lat_str.data());
    const size_t lat_end = lat_begin + node->surface().size();
    if (lat_begin == lat_end && node->subnodes.empty()) continue;

    // lattice バイト範囲を元の raw_text バイト範囲へ逆写像
    size_t orig_begin = raw_text.size();
    size_t orig_end = 0;
    bool mapped = false;
    for (const auto& seg : segs) {
      if (lat_end <= seg.norm_begin || lat_begin >= seg.norm_end) continue;
      const size_t local_nb =
          (lat_begin > seg.norm_begin) ? (lat_begin - seg.norm_begin) : 0;
      const size_t local_ne =
          std::min(lat_end, seg.norm_end) - seg.norm_begin;
      size_t ob = 0, oe = 0;
      if (MapEditSpan(seg.edits, local_nb, local_ne,
                      seg.norm_end - seg.norm_begin,
                      seg.raw_end - seg.raw_begin, &ob, &oe)) {
        orig_begin = std::min(orig_begin, seg.raw_begin + ob);
        orig_end = std::max(orig_end, seg.raw_begin + oe);
        mapped = true;
      }
    }
    if (!mapped) {
      orig_begin = prev_orig_end;
      orig_end = prev_orig_end;
    }
    orig_begin = std::clamp(orig_begin, prev_orig_end, raw_text.size());
    orig_end = std::clamp(orig_end, orig_begin, raw_text.size());
    prev_orig_end = orig_end;

    if (!first_tok) out.push_back(',');
    first_tok = false;

    out.append("{\"surface\":");
    AppendJsonEscaped(&out, node->surface());
    absl::StrAppend(&out, ",\"orig_begin\":", orig_begin, ",\"orig_end\":",
                    orig_end, ",\"semiotic\":",
                    node->has_semiotic_type() ? "true" : "false",
                    ",\"parts\":[");
    bool first_part = true;
    for (const auto& sub : node->subnodes) {
      if (!first_part) out.push_back(',');
      first_part = false;
      const auto acc = sub.accent();
      bool phrase_start = acc.has_value() ? acc->phrase_start : false;
      unsigned int acc_type = acc.has_value() ? acc->type : 0;
      out.append("{\"pron\":");
      AppendJsonEscaped(&out, sub.pron());
      absl::StrAppend(&out, ",\"phrase_start\":",
                      phrase_start ? "true" : "false",
                      ",\"accent_type\":", acc_type, "}");
    }
    out.append("]}");
  }
  out.append("]}");
  return out;
}

void* CreateImpl(const char* model_path) {
  if (!model_path) return nullptr;
  absl::Status icu_status = mecari::web_demo::EnsureIcuDataInitialized();
  if (!icu_status.ok()) {
    return nullptr;
  }
  auto buffer = std::make_unique<std::string>();
  absl::Status st =
      mecari::filesystem::GetContents(model_path, buffer.get(), /*is_binary=*/true);
  if (!st.ok()) {
    return nullptr;
  }
  auto res_or =
      mecari::OwnedJapaneseAnalyzerLinearResources::BuildFromRoot(std::move(buffer));
  if (!res_or.ok()) {
    return nullptr;
  }
  auto handle = std::make_unique<BridgeHandle>();
  handle->analyzer = std::make_unique<AnalyzerT>(std::move(*res_or));
  return handle.release();
}

const char* AnalyzeImpl(void* handle, const char* raw_text_c,
                        const char* constraints_tsv_c) {
  if (!handle || !raw_text_c) {
    return AllocCStr(MakeErrorJson("invalid handle or text"));
  }
  const auto* h = static_cast<BridgeHandle*>(handle);
  const absl::string_view raw_text(raw_text_c);
  if (raw_text.empty()) {
    return AllocCStr("{\"ok\":true,\"constrained\":false,\"tokens\":[]}");
  }

  const absl::string_view constraints_tsv(
      constraints_tsv_c ? constraints_tsv_c : "");
  const std::vector<ConstraintSpan> constraints =
      ParseConstraints(constraints_tsv, raw_text.size());

  // 1. 制約ありモードの試行
  if (!constraints.empty()) {
    mecari::AnnotatedSentence sentence;
    std::vector<SegmentMap> segs;
    size_t cursor = 0;
    size_t norm_cursor = 0;
    bool seg_ok = true;

    auto add_segment = [&](size_t rb, size_t re, absl::string_view pron) {
      if (rb >= re) return true;
      SegmentMap seg;
      seg.raw_begin = rb;
      seg.raw_end = re;
      auto norm_or = mecari::NormalizeAndRewrite(
          mecari::NormalizeTextOptions{}, raw_text.substr(rb, re - rb),
          &seg.edits);
      if (!norm_or.ok()) return false;
      seg.norm_text = std::move(*norm_or);
      if (seg.norm_text.empty()) return true;
      seg.norm_begin = norm_cursor;
      seg.norm_end = norm_cursor + seg.norm_text.size();
      norm_cursor = seg.norm_end;

      auto* tok = sentence.add_tokens();
      tok->set_surface(seg.norm_text);
      if (pron.empty()) {
        tok->set_token_type(mecari::Token::COMPOUND);
      } else {
        tok->set_token_type(mecari::Token::TOKEN);
        auto* pp = tok->add_pron_parts();
        pp->set_pron(std::string(pron));
      }
      segs.push_back(std::move(seg));
      return true;
    };

    for (const auto& sp : constraints) {
      if (sp.begin > cursor && !add_segment(cursor, sp.begin, "")) {
        seg_ok = false;
        break;
      }
      if (!add_segment(sp.begin, sp.end, sp.pron)) {
        seg_ok = false;
        break;
      }
      cursor = sp.end;
    }
    if (seg_ok && cursor < raw_text.size() &&
        !add_segment(cursor, raw_text.size(), "")) {
      seg_ok = false;
    }

    if (seg_ok && sentence.tokens_size() > 0) {
      mecari::JapaneseLatticeMecari lattice(/*debug=*/false);
      auto nodes_or = h->analyzer->Analyze(sentence, &lattice, nullptr);
      if (nodes_or.ok() && !nodes_or->empty()) {
        absl::Status acc_st =
            h->analyzer->PredictAccents(&lattice, *nodes_or, nullptr);
        if (acc_st.ok()) {
          return AllocCStr(SerializeNodesJson(raw_text, lattice, *nodes_or,
                                              segs, /*constrained=*/true));
        }
      }
    }
  }

  // 2. 無制約モード (フォールバックおよび通常パス)
  SegmentMap full_seg;
  full_seg.raw_begin = 0;
  full_seg.raw_end = raw_text.size();
  auto norm_or = mecari::NormalizeAndRewrite(mecari::NormalizeTextOptions{},
                                             raw_text, &full_seg.edits);
  if (!norm_or.ok()) {
    return AllocCStr(MakeErrorJson(norm_or.status().message()));
  }
  full_seg.norm_text = std::move(*norm_or);
  // 末尾スペースを安全に扱う
  while (!full_seg.norm_text.empty() &&
         (full_seg.norm_text.back() == ' ' || full_seg.norm_text.back() == '\t')) {
    full_seg.norm_text.pop_back();
  }
  if (full_seg.norm_text.empty()) {
    return AllocCStr("{\"ok\":true,\"constrained\":false,\"tokens\":[]}");
  }
  full_seg.norm_begin = 0;
  full_seg.norm_end = full_seg.norm_text.size();

  mecari::JapaneseLatticeMecari lattice(/*debug=*/false);
  auto nodes_or = h->analyzer->Analyze(full_seg.norm_text, &lattice, nullptr);
  if (!nodes_or.ok()) {
    return AllocCStr(MakeErrorJson(nodes_or.status().message()));
  }
  absl::Status acc_st =
      h->analyzer->PredictAccents(&lattice, *nodes_or, nullptr);
  if (!acc_st.ok()) {
    return AllocCStr(MakeErrorJson(acc_st.message()));
  }
  std::vector<SegmentMap> segs;
  segs.push_back(std::move(full_seg));
  return AllocCStr(SerializeNodesJson(raw_text, lattice, *nodes_or, segs,
                                      /*constrained=*/false));
}

}  // namespace

extern "C" {

void* mecari_bridge_create(const char* model_path) {
#if MECARI_BRIDGE_HAS_EXCEPTIONS
  try {
    return CreateImpl(model_path);
  } catch (...) {
    return nullptr;
  }
#else
  return CreateImpl(model_path);
#endif
}

void mecari_bridge_destroy(void* handle) {
  if (handle) {
    delete static_cast<BridgeHandle*>(handle);
  }
}

const char* mecari_bridge_analyze(void* handle, const char* raw_text_c,
                                  const char* constraints_tsv_c) {
#if MECARI_BRIDGE_HAS_EXCEPTIONS
  try {
    return AnalyzeImpl(handle, raw_text_c, constraints_tsv_c);
  } catch (...) {
    // エラー JSON の構築自体が失敗する (メモリ枯渇等) 可能性もあるため、その場合は nullptr を返す。
    // Python 側は nullptr を {"ok": false} として扱い、従来経路へフォールバックする。
    try {
      return AllocCStr(MakeErrorJson("internal exception"));
    } catch (...) {
      return nullptr;
    }
  }
#else
  return AnalyzeImpl(handle, raw_text_c, constraints_tsv_c);
#endif
}

void mecari_bridge_free_str(const char* str) {
  if (str) {
    std::free(const_cast<char*>(str));
  }
}

}  // extern "C"
