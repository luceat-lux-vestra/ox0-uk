{-# LANGUAGE OverloadedStrings #-}
-- | Pure-Haskell public artifact staging and SHA-256 manifest generation.
--
-- Replaces custom C FFI @AtomicFs.hsc@: refuses pre-existing staging directories,
-- writes strictly the 4 allowlisted core public files plus verified static assets
-- under @assets/@ via temporary sibling files + @renameFile@, enforces strict
-- non-symlink regular-file validation on directory load, and emits a verifiable
-- pure-Haskell SHA-256 manifest covering every staged file and asset.
module Ox0.Site.Staging
  ( publicFileNames
  , stagePublicArtifacts
  , loadPublicArtifacts
  , loadOptionalAssetsDir
  , computeManifest
  , writeAtomic
  ) where

import Control.Exception (IOException, bracketOnError, finally, onException, try)
import Control.Monad (unless)
import Data.ByteString (ByteString)
import qualified Data.ByteString as BS
import Data.List (sort, stripPrefix)
import qualified Data.Map.Strict as Map
import Data.Text (Text)
import Ox0.Crypto.Sha256 (sha256Hex)
import Ox0.Site.Contract (PublicArtifactSet (..), isValidAssetFileName, maxPublicAssets)
import System.Directory
  ( createDirectory
  , doesPathExist
  , listDirectory
  , removeFile
  , removePathForcibly
  , renameFile
  )
import System.FilePath ((</>), dropTrailingPathSeparator, takeDirectory, takeFileName)
import System.IO (Handle, hClose, hSetBinaryMode, openBinaryTempFileWithDefaultPermissions)
import System.IO.Error (isDoesNotExistError)
import System.Posix.Files (FileStatus, getFdStatus, getSymbolicLinkStatus, isDirectory, isRegularFile, isSymbolicLink)
import System.Posix.IO
  ( OpenFileFlags (..)
  , OpenMode (ReadOnly)
  , closeFd
  , defaultFileFlags
  , fdToHandle
  , openFd
  )

publicFileNames :: [FilePath]
publicFileNames = ["index.html", "styles.css", "robots.txt", "sitemap.xml"]

computeManifest :: PublicArtifactSet -> Map.Map FilePath Text
computeManifest art =
  Map.union
    (Map.fromList
      [ ("index.html",  sha256Hex (pasIndexHtml art))
      , ("styles.css",  sha256Hex (pasStylesCss art))
      , ("robots.txt",  sha256Hex (pasRobotsTxt art))
      , ("sitemap.xml", sha256Hex (pasSitemapXml art))
      ])
    (Map.map sha256Hex (pasAssets art))

assetFileNameFromRelPath :: FilePath -> Either String FilePath
assetFileNameFromRelPath relPath =
  case stripPrefix "assets/" relPath of
    Just fname | isValidAssetFileName fname -> Right fname
    _ -> Left ("invalid staged asset path: " <> relPath)

-- | Stage the verified public files and any bundled static assets into a fresh,
-- non-existent directory, verifying the exact resulting tree before returning
-- the full SHA-256 manifest.
stagePublicArtifacts :: FilePath -> PublicArtifactSet -> IO (Either String (Map.Map FilePath Text))
stagePublicArtifacts stageDir art
  | Map.size (pasAssets art) > maxPublicAssets =
      pure (Left "refusing to stage: too many static assets")
  | otherwise =
      case mapM (\(k, v) -> fmap (, v) (assetFileNameFromRelPath k)) (Map.toAscList (pasAssets art)) of
        Left err -> pure (Left err)
        Right validatedAssets -> do
          exists <- doesPathExist stageDir
          if exists
            then pure (Left ("refusing to stage into pre-existing path: " <> stageDir))
            else do
              eMkdir <- try (createDirectory stageDir) :: IO (Either IOException ())
              case eMkdir of
                Left ex ->
                  pure (Left ("failed to create staging directory " <> stageDir <> ": " <> show ex))
                Right () -> do
                  let cleanup = do
                        _ <- try (removePathForcibly stageDir) :: IO (Either IOException ())
                        pure ()
                  eStage <- try (stageWork validatedAssets `onException` cleanup) :: IO (Either IOException (Map.Map FilePath Text))
                  case eStage of
                    Right manifest -> pure (Right manifest)
                    Left ex ->
                      pure (Left ("staging failed in " <> stageDir <> ": " <> show ex))
  where
    stageWork validatedAssets = do
      writeAtomic (stageDir </> "index.html")  (pasIndexHtml art)
      writeAtomic (stageDir </> "styles.css")  (pasStylesCss art)
      writeAtomic (stageDir </> "robots.txt")  (pasRobotsTxt art)
      writeAtomic (stageDir </> "sitemap.xml") (pasSitemapXml art)
      if null validatedAssets
        then do
          entries <- listDirectory stageDir
          unless (sort entries == sort publicFileNames) $
            ioError (userError "staged directory contents violated 4-file contract")
        else do
          let assetsDir = stageDir </> "assets"
          createDirectory assetsDir
          mapM_ (\(fname, bytes) -> writeAtomic (assetsDir </> fname) bytes) validatedAssets
          entries <- listDirectory stageDir
          unless (sort entries == sort ("assets" : publicFileNames)) $
            ioError (userError "staged directory contents violated public artifact contract")
          assetEntries <- listDirectory assetsDir
          unless (sort assetEntries == sort (map fst validatedAssets)) $
            ioError (userError "staged assets directory contents violated asset contract")
      pure (computeManifest art)

writeAtomic :: FilePath -> ByteString -> IO ()
writeAtomic target bytes =
  bracketOnError
    (openBinaryTempFileWithDefaultPermissions (takeDirectory target) (takeFileName target <> ".tmp"))
    (\(tmp, handle) -> do
      _ <- try (hClose handle) :: IO (Either IOException ())
      _ <- try (removeFile tmp) :: IO (Either IOException ())
      pure ())
    (\(tmp, handle) -> do
      BS.hPut handle bytes
      hClose handle
      renameFile tmp target)

-- | Load strictly the 4 canonical regular (non-symlink) public files plus any
-- verified static raster files inside @assets/@, enforcing a per-file byte cap
-- during reading. Rejects missing files, unexpected extra files/subdirectories,
-- empty @assets/@, invalid asset names, oversized files, and symbolic links
-- using @lstat@ on directories and @O_NOFOLLOW@ + @fstat@ on every file read.
loadPublicArtifacts :: Int -> FilePath -> IO (Either String PublicArtifactSet)
loadPublicArtifacts maxBytes rawDir = do
  let dir = dropTrailingPathSeparator rawDir
  eDirStat <- try (getSymbolicLinkStatus dir) :: IO (Either IOException FileStatus)
  case eDirStat of
    Left ex ->
      pure (Left ("site directory does not exist or cannot be inspected: " <> dir <> ": " <> show ex))
    Right st
      | isSymbolicLink st ->
          pure (Left ("site directory must not be a symbolic link: " <> dir))
      | not (isDirectory st) ->
          pure (Left ("site path is not a directory: " <> dir))
      | otherwise -> do
          eEntries <- try (listDirectory dir) :: IO (Either IOException [FilePath])
          case eEntries of
            Left ex ->
              pure (Left ("cannot list site directory " <> dir <> ": " <> show ex))
            Right entries -> do
              let missing = filter (`notElem` entries) publicFileNames
                  allowed = "assets" : publicFileNames
                  extras  = filter (`notElem` allowed) entries
              if not (null missing)
                then pure (Left ("missing public files: " <> unwords missing))
                else if not (null extras)
                  then pure (Left ("unexpected extra entries in public site directory: " <> unwords extras))
                  else do
                    eAssets <- if "assets" `elem` entries
                      then readAssetsDir maxBytes (dir </> "assets")
                      else pure (Right Map.empty)
                    case eAssets of
                      Left err -> pure (Left err)
                      Right assets -> readCoreFiles maxBytes dir assets

-- | Load verified static assets from an optional @assets/@ directory under a
-- per-file byte cap. Returns an empty map only if the path does not exist;
-- symlinks, non-directories, empty directories, invalid filenames, oversized
-- files, and unreadable files fail closed.
loadOptionalAssetsDir :: Int -> FilePath -> IO (Either String (Map.Map FilePath ByteString))
loadOptionalAssetsDir maxBytes rawDir = do
  let assetsDir = dropTrailingPathSeparator rawDir
  eStat <- try (getSymbolicLinkStatus assetsDir) :: IO (Either IOException FileStatus)
  case eStat of
    Left ex | isDoesNotExistError ex -> pure (Right Map.empty)
    Left ex -> pure (Left ("cannot stat assets directory " <> assetsDir <> ": " <> show ex))
    Right st
      | isSymbolicLink st -> pure (Left ("assets directory must not be a symbolic link: " <> assetsDir))
      | not (isDirectory st) -> pure (Left ("assets entry is not a directory: " <> assetsDir))
      | otherwise -> readListedAssetsDir maxBytes assetsDir

readAssetsDir :: Int -> FilePath -> IO (Either String (Map.Map FilePath ByteString))
readAssetsDir maxBytes assetsDir = do
  eStat <- try (getSymbolicLinkStatus assetsDir) :: IO (Either IOException FileStatus)
  case eStat of
    Left ex -> pure (Left ("cannot stat assets directory " <> assetsDir <> ": " <> show ex))
    Right st
      | isSymbolicLink st -> pure (Left ("assets directory must not be a symbolic link: " <> assetsDir))
      | not (isDirectory st) -> pure (Left ("assets entry is not a directory: " <> assetsDir))
      | otherwise -> readListedAssetsDir maxBytes assetsDir

readListedAssetsDir :: Int -> FilePath -> IO (Either String (Map.Map FilePath ByteString))
readListedAssetsDir maxBytes assetsDir = do
  eEntries <- try (listDirectory assetsDir) :: IO (Either IOException [FilePath])
  case eEntries of
    Left ex -> pure (Left ("cannot list assets directory: " <> show ex))
    Right [] -> pure (Left ("assets directory must not be empty: " <> assetsDir))
    Right files
      | length files > maxPublicAssets ->
          pure (Left ("assets directory exceeds maximum static asset count: " <> assetsDir))
      | otherwise ->
          let badNames = filter (not . isValidAssetFileName) files
          in if not (null badNames)
               then pure (Left ("unexpected asset entry in assets directory: " <> unwords (sort badNames)))
               else readAssetBytes maxBytes assetsDir (sort files)

readAssetBytes :: Int -> FilePath -> [FilePath] -> IO (Either String (Map.Map FilePath ByteString))
readAssetBytes maxBytes assetsDir = go Map.empty
  where
    go acc [] = pure (Right acc)
    go acc (f:fs) = do
      eBytes <- readRegularNonSymlinkBounded maxBytes assetsDir f
      case eBytes of
        Left err -> pure (Left err)
        Right bs -> go (Map.insert ("assets/" <> f) bs acc) fs

readCoreFiles :: Int -> FilePath -> Map.Map FilePath ByteString -> IO (Either String PublicArtifactSet)
readCoreFiles maxBytes dir assets = do
  eIdx <- readRegularNonSymlinkBounded maxBytes dir "index.html"
  eCss <- readRegularNonSymlinkBounded maxBytes dir "styles.css"
  eRob <- readRegularNonSymlinkBounded maxBytes dir "robots.txt"
  eSmp <- readRegularNonSymlinkBounded maxBytes dir "sitemap.xml"
  pure (PublicArtifactSet <$> eIdx <*> eCss <*> eRob <*> eSmp <*> pure assets)

-- | Open a file with @O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC@, confirm via @fstat@
-- that the opened descriptor is a regular file, and read at most @maxBytes@
-- bytes without allocating unbounded memory.
readRegularNonSymlinkBounded :: Int -> FilePath -> FilePath -> IO (Either String ByteString)
readRegularNonSymlinkBounded maxBytes dir f
  | maxBytes < 0 = pure (Left ("invalid max_live_file_bytes: " <> show maxBytes))
  | otherwise = do
      let full = dir </> f
          flags = defaultFileFlags { nofollow = True, nonBlock = True, cloexec = True }
      eOpened <- try (openCheckedHandle full flags) :: IO (Either IOException (Either String Handle))
      case eOpened of
        Left ex -> pure (Left ("cannot open public entry " <> f <> ": " <> show ex))
        Right (Left err) -> pure (Left err)
        Right (Right h) -> do
          eBytes <- try ((hSetBinaryMode h True >> readHandleBounded maxBytes f h) `finally` hClose h) :: IO (Either IOException (Either String ByteString))
          case eBytes of
            Left ex -> pure (Left ("cannot read public entry " <> f <> ": " <> show ex))
            Right r -> pure r
  where
    openCheckedHandle full flags =
      bracketOnError (openFd full ReadOnly flags) closeFd $ \fd -> do
        st <- getFdStatus fd
        if not (isRegularFile st)
          then do
            closeFd fd
            pure (Left ("public entry is not a regular file: " <> f))
          else Right <$> fdToHandle fd

readHandleBounded :: Int -> FilePath -> Handle -> IO (Either String ByteString)
readHandleBounded maxBytes f h = go 0 []
  where
    limit = maxBytes + 1
    go total chunks = do
      let remaining = limit - total
          chunkSize = min 65536 remaining
      chunk <- BS.hGetSome h chunkSize
      if BS.null chunk
        then pure (Right (BS.concat (reverse chunks)))
        else
          let total' = total + BS.length chunk
          in if total' > maxBytes
               then pure (Left ("public file exceeds max_live_file_bytes (" <> show maxBytes <> "): " <> f))
               else go total' (chunk : chunks)
