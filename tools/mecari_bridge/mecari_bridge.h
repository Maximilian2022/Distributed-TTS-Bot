#ifndef TOOLS_MECARI_BRIDGE_MECARI_BRIDGE_H_
#define TOOLS_MECARI_BRIDGE_MECARI_BRIDGE_H_

#ifdef __cplusplus
extern "C" {
#endif

// 学習済みモデル (例: mecari_prons_pitch.bin) をロードし、スレッドセーフな解析ハンドルを返す。
// 失敗時は nullptr を返す。
void* mecari_bridge_create(const char* model_path);

// ハンドルを破棄する。
void mecari_bridge_destroy(void* handle);

// raw_text (UTF-8) を解析し、JSON 文字列 (UTF-8) を返す。
// constraints_tsv が非空の場合は "begin_byte\tend_byte\tpron\n..." 形式の読み制約を適用する。
// 返却ポインタは呼び出し元が mecari_bridge_free_str() で解放すること。
const char* mecari_bridge_analyze(void* handle, const char* raw_text, const char* constraints_tsv);

// mecari_bridge_analyze() が返した文字列を解放する。
void mecari_bridge_free_str(const char* str);

#ifdef __cplusplus
}
#endif

#endif  // TOOLS_MECARI_BRIDGE_MECARI_BRIDGE_H_
