<?php

namespace MediaWiki\Extension\OfflineWikipediaCompat;

use MediaWiki\Extension\Scribunto\Engines\LuaCommon\LibraryBase;

class WikibaseLuaLibrary extends LibraryBase {

	public function register(): array {
		return $this->getEngine()->registerInterface(
			__DIR__ . '/../lua/mw.wikibase.lua',
			[],
			[]
		);
	}
}
