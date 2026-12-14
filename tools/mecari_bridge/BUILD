load("@rules_cc//cc:cc_binary.bzl", "cc_binary")

package(
    default_visibility = ["//visibility:public"],
)

cc_binary(
    name = "libmecari_bridge.so",
    srcs = [
        "mecari_bridge.cc",
        "mecari_bridge.h",
    ],
    linkshared = True,
    deps = [
        "//mecari:corpus_cc_proto",
        "//mecari:filesystem",
        "//mecari:input_normalization",
        "//mecari:japanese_analyzer_linear",
        "//mecari:japanese_analyzer_linear_resources",
        "//mecari:japanese_lattice_mecari",
        "//mecari:japanese_node_mecari",
        "//mecari/pitch_accent:japanese_accent_label",
        "//mecari/web_demo:wasm_icu_init",
        "@abseil-cpp//absl/status",
        "@abseil-cpp//absl/status:statusor",
        "@abseil-cpp//absl/strings",
        "@icu//icu4c/source/common:platform",
    ],
)
