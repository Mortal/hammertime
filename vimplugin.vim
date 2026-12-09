" Hammertime Vim plugin: buffers and key bindings for editing a git rebase
" todo list with htime.py (see README.md). Loaded via :py3file below.
let s:path = expand('<sfile>:p:h')

py3 <<EOF
try:
	import hammertime.vimplugin
except ImportError:
	sys.path.append(vim.eval("expand('<sfile>:p:h:h')"))
	import hammertime.vimplugin
EOF
exec 'py3file '..s:path..'/vimplugin.py'

" Open the commit under the cursor in a new scratch buffer for hand-editing.
function HtimeEdit()
	let l:rebaseline = getline('.')
	let l:rebasebuf = bufnr()
	let l:mo = matchlist(l:rebaseline, '^\([presf]\>\|pick\|reword\|edit\|squash\|fixup\)\s*\([0-9a-f]\{4,}\)')
	echom len(l:mo)
	if len(l:mo) > 0
		let l:editwin = HtimeEditBufWin()
		" Switch to an existing unmodified edit buffer or create a new one.
		if l:editwin == 0 || getbufvar(g:htimeeditbuf, '&modified')
			new
			let g:htimeeditbuf = bufnr()
		else
			exec l:editwin.'wincmd w'
		endif
		let b:rebaseline = l:rebaseline
		let b:rebasebuf = l:rebasebuf
		exec "silent file ".fnameescape('HAMMERTIME: '.l:rebaseline)
		set buftype=acwrite ft=git modifiable
		exec 'silent %!git show --full-index --stat -U3 '.shellescape(l:mo[2], 1).' -- || :'
		set nomodified
		autocmd BufWriteCmd <buffer> :call HtimeEditWrite()
	endif
endfunction

function HtimeEditBg()
	let l:editwin = HtimeEditBufWin()
	if l:editwin == 0 || getbufvar(g:htimeeditbuf, '&modified')
		call HtimeEdit()
		" Move back to our window
		wincmd j
	else
		" Close the existing edit buffer (fails if it is modified).
		exec l:editwin.'wincmd c'
	endif
endfunction

" Returns the window number of g:htimeeditbuf if it is in the current tab.
function HtimeEditBufWin()
	if !exists('g:htimeeditbuf')
		return 0
	endif
	if !bufexists(g:htimeeditbuf) || !getbufvar(g:htimeeditbuf, '&buflisted')
		return 0
	endif
	" Find the window in the current tab page displaying the edit buffer;
	" if it is hidden (e.g. the buffer was replaced with :enew after a
	" write), there is nothing to update.
	for l:i in range(1, winnr('$'))
		if winbufnr(l:i) == g:htimeeditbuf
			return l:i
		endif
	endfor
	return 0
endfunction

function HtimeCursorMoved()
	if mode() != "n"
		" Since the current implementation moves window and back again,
		" we would interrupt any visual mode selection, so just skip
		" doing this update if the user is in visual mode.
		return
	endif
	" When the user moves the cursor in the gitrebase window,
	" update the edit buffer (if it is already open and not yet modified).
	let l:editwin = HtimeEditBufWin()
	if l:editwin == 0 || getbufvar(g:htimeeditbuf, '&modified')
		return
	endif
	let l:rebaseline = getline('.')
	let l:mo = matchlist(l:rebaseline, '^\([presf]\>\|pick\|reword\|edit\|squash\|fixup\)\s*\([0-9a-f]\{4,}\)')
	if len(l:mo) > 0
		" Avoid re-running htime.py on every CursorMoved event while the
		" cursor is on the line that the edit buffer already shows.
		if getbufvar(g:htimeeditbuf, 'rebaseline') == l:rebaseline
			return
		endif
		let l:rebasewin = winnr()
		exec l:editwin.'wincmd w'
		let b:rebaseline = l:rebaseline
		exec "silent file ".fnameescape('HAMMERTIME: '.l:rebaseline)
		set buftype=acwrite ft=git modifiable
		exec 'silent %!git show --full-index --stat -U3 '.shellescape(l:mo[2], 1).' -- || :'
		set nomodified
		exec l:rebasewin.'wincmd w'
	endif
endfunction
" Register CursorMoved in all gitrebase buffers.
au FileType gitrebase au! CursorMoved <buffer=abuf> silent! call HtimeCursorMoved()

" On :w in the scratch buffer: feed the edited patch to "htime write",
" then update the todo list buffer with the result of "htime update".
function HtimeEditWrite()
	let l:rebaseline = b:rebaseline
	let l:rebasebuf = b:rebasebuf
	exec 'silent %!python3 '.s:path.'/htime.py write --rebaseline '.shellescape(l:rebaseline, 1).' || :'
	let l:result = getline('$')
	if l:result =~# '^{'
		set nomodified
		exec 'silent buffer! '.l:rebasebuf
		exec 'silent %!python3 '.s:path.'/htime.py update --rebaseline '.shellescape(l:rebaseline, 1).' --result '.shellescape(l:result, 1).' || :'
		" Unfortunately we cannot force-close the window after writing,
		" so in case the user uses ":w" instead of ":wq", we use :enew
		" here to leave a new empty buffer behind.
		enew
	endif
endfunction

" Key bindings in gitrebase buffers:
" <Leader>j/k move the line down/up, Enter edits the commit's diff.
au FileType gitrebase nnoremap <silent> <buffer> <Leader>j :py3 hammertime.vimplugin.htime_cmd("move", "down")<CR>
au FileType gitrebase nnoremap <silent> <buffer> <Leader>k :py3 hammertime.vimplugin.htime_cmd("move", "up")<CR>
au FileType gitrebase nnoremap <silent> <buffer> <Leader>J :py3 hammertime.vimplugin.htime_cmd("swap", "down")<CR>
au FileType gitrebase nnoremap <silent> <buffer> <Leader>K :py3 hammertime.vimplugin.htime_cmd("swap", "up")<CR>
au FileType gitrebase nnoremap <silent> <buffer> <Leader><Leader> :py3 hammertime.vimplugin.htime_go()<CR>
au FileType gitrebase nnoremap <silent> <buffer> <CR> :call HtimeEdit()<CR>
au FileType gitrebase nnoremap <silent> <buffer> <Space> :call HtimeEditBg()<CR>
