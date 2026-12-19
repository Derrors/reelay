import type { Dispatch, SetStateAction } from 'react';
import type { Obj } from '@/lib/values';

/** 插件设置编辑器只读写自己那一段：plugins.<插件名>；savedSection 为当前已保存配置，供检测未保存草稿。 */
type SetSection = (update: (section: Obj) => Obj) => void;
export interface PluginEditorProps { section: Obj; setSection: SetSection; savedSection?: Obj }
/** 设置页传给编辑器外壳的完整配置。 */
export interface PluginConfigProps { config: Obj; setConfig: Dispatch<SetStateAction<Obj>>; saved?: Obj }
